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
import logging
import zipfile
import json
import re
import subprocess
import sys
from typing import Any
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
import mimetypes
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
from .qa import QAReportBuilder
from .object_storage import R2ArtifactStore


logger = logging.getLogger("bcs.api")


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
    # Optional for older clients. The API selects trusted profiles from the
    # integrated files when omitted; clients never need to know internal IDs.
    profile_id: str | None = Field(default=None, min_length=1, max_length=80)


class RemoteQAResultCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    check_id: str = Field(min_length=1, max_length=80)
    exit_code: int | None = Field(default=None, ge=-255, le=255)
    stdout: str = Field(default="", max_length=65536)
    stderr: str = Field(default="", max_length=65536)
    timed_out: bool = False
    blocked: bool = False
    reason: str = Field(default="", max_length=1000)


class RemoteQAHeartbeatInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt: int = Field(ge=1, le=1000000)


class RemoteQAResultInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt: int = Field(ge=1, le=1000000)
    commit_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    started_at: datetime
    finished_at: datetime
    checks: list[RemoteQAResultCheck] = Field(min_length=1, max_length=50)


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


def _package_docx_workspace(workspace_root: Path) -> str:
    """Run the fixed stdlib-only DOCX packager against a trusted BCS worktree."""
    try:
        root = Path(workspace_root).resolve(strict=True)
        if not root.is_dir():
            raise RuntimeError("The document workspace is not a directory.")
        script = Path(__file__).resolve().parents[2] / "qa_scripts" / "docx_packager.py"
        if not script.is_file():
            raise RuntimeError("The trusted DOCX packager script is missing.")
        result = subprocess.run(
            [sys.executable, "-I", str(script), str(root)],
            cwd=str(root), capture_output=True, text=True, timeout=60, shell=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("The trusted DOCX packaging operation could not execute.") from exc
    output = (result.stdout + "\n" + result.stderr).strip()
    if result.returncode != 0:
        raise RuntimeError(output[-1000:] or "DOCX packaging failed without diagnostic output.")
    return output[-1000:]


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
    mode_name = os.environ.get("BCS_TASK_WORKER_MODE", "autonomous").strip().lower()
    try:
        mode = OperatingMode(mode_name)
    except ValueError as exc:
        raise RuntimeError("BCS_TASK_WORKER_MODE must be supervised or autonomous.") from exc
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
    artifact_store: R2ArtifactStore | None = None,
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
        mode_name = os.environ.get("BCS_TASK_WORKER_MODE", "autonomous").strip().lower()
        try:
            worker_mode = OperatingMode(mode_name)
        except ValueError as exc:
            raise RuntimeError("BCS_TASK_WORKER_MODE must be supervised or autonomous.") from exc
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
                        if remote_qa_enabled:
                            try:
                                workspace = active_git_manager.workspace_for_task(record.task)
                                workspace_root = Path(workspace.root).resolve(strict=True)
                                workspace_root.relative_to(active_git_manager.worktree_root.resolve(strict=True))
                                packaging_output = _package_docx_workspace(workspace_root)
                                item["artifact_packaging"] = {
                                    "status": "passed",
                                    "details": packaging_output,
                                    "execution": "trusted_stdlib_packager",
                                }
                            except (ValueError, RuntimeError, OSError) as exc:
                                item["state"] = "partial"
                                item["artifact_packaging"] = {
                                    "status": "blocked", "reason": str(exc)[:1000],
                                }
                                return outcomes
                            continue
                        try:
                            mode = OperatingMode(os.environ.get(
                                "BCS_QA_MODE", os.environ.get("BCS_TASK_WORKER_MODE", "autonomous")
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
                    elif remote_qa_enabled:
                        try:
                            remote_job = active_job_service.enqueue_workflow(
                                "integration_qa",
                                (integration.integration_id,),
                                job["requested_by"],
                                metadata={
                                    "integration_id": integration.integration_id,
                                    "profile_ids": profile_ids,
                                    "commit_sha": integration.commit_sha,
                                },
                            )
                            qa_status = "queued_remote"
                            qa_reason = (
                                "Integration completed. Executable QA was queued for the "
                                "authenticated remote Docker agent; the artifact is not verified yet."
                            )
                            qa_details = {
                                "qa_job_id": remote_job["job_id"],
                                "qa_status_url": f"/v1/execution-jobs/{remote_job['job_id']}",
                            }
                        except (KeyError, ValueError, RuntimeError) as exc:
                            qa_status = "blocked"
                            qa_reason = f"Remote executable QA could not be queued: {str(exc)[:800]}"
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
                                "BCS_QA_MODE", os.environ.get("BCS_TASK_WORKER_MODE", "autonomous")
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
            profile_ids = job["metadata"].get("profile_ids")
            if profile_ids is None:
                legacy_profile_id = job["metadata"].get("profile_id")
                profile_ids = [legacy_profile_id] if legacy_profile_id else []
            profiles = _qa_profiles_from_environment()
            selected_profiles = (
                [profiles.get(item) for item in profile_ids]
                if isinstance(profile_ids, list) and profile_ids
                and all(isinstance(item, str) for item in profile_ids)
                else []
            )
            profile_checks = tuple(
                check for selected in selected_profiles if selected for check in selected
            )
            image = os.environ.get("BCS_QA_DOCKER_IMAGE", "").strip()
            allowed_images = frozenset(
                item.strip() for item in os.environ.get("BCS_QA_ALLOWED_IMAGES", "").split(",")
                if item.strip()
            )
            if (not integration_id or not selected_profiles
                or any(selected is None for selected in selected_profiles)
                or not profile_checks or not image or image not in allowed_images):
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
                ) for item in profile_checks
            )
            try:
                mode = OperatingMode(os.environ.get(
                    "BCS_QA_MODE", os.environ.get("BCS_TASK_WORKER_MODE", "autonomous")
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
    remote_qa_enabled = os.environ.get("BCS_QA_REMOTE_AGENT_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
    active_job_service = execution_job_service or ExecutionJobService(
        active_runtime.store, active_runtime.scheduler,
        execution_handler=execution_handler,
        excluded_job_types=("integration_qa",) if remote_qa_enabled else (),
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
        active_artifact_store = (
            artifact_store if artifact_store is not None
            else R2ArtifactStore.from_environment()
        )
    except RuntimeError as exc:
        raise RuntimeError("BCS Cloudflare R2 configuration is invalid.") from exc
    app.state.bcs_artifact_store = active_artifact_store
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
        "BCS_QA_MODE", os.environ.get("BCS_TASK_WORKER_MODE", "autonomous")
    ).strip().lower()
    app.state.bcs_docker_executable = os.environ.get("BCS_DOCKER_EXECUTABLE", "docker")
    app.state.bcs_remote_qa_enabled = remote_qa_enabled
    app.state.bcs_remote_qa_last_seen = None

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
            "artifact_storage": "r2_ready" if app.state.bcs_artifact_store is not None else "not_configured",
            "database_backend": getattr(active_runtime.store, "backend_name", "unknown"),
            "project_workspaces": "ready" if active_git_manager is not None else "disabled",
            "registered_workers": len(registered_workers),
            "model_provider_count": len(active_runtime.providers.provider_ids()),
            "model_provider_ids": list(active_runtime.providers.provider_ids()),
            "build_execution": (
                "ready" if execution_handler is not None and registered_workers else "disabled"
            ),
            "executable_qa": (
                "remote_runner_ready" if remote_qa_enabled and app.state.bcs_remote_qa_last_seen
                and (datetime.now(timezone.utc) - app.state.bcs_remote_qa_last_seen).total_seconds() <= 120
                else "remote_runner_waiting_for_agent" if remote_qa_enabled
                else "configuration_present_runner_unverified" if os.environ.get("BCS_QA_DOCKER_IMAGE", "").strip()
                else "not_configured"
            ),
        }

    @app.get("/v1/providers/health")
    def provider_health(principal: Principal = Depends(require_principal)):
        """Return authenticated, secret-free model routing diagnostics."""
        require_scope(principal, "tasks:read")
        return {
            "assistant": "BCS",
            "providers": active_runtime.providers.health_snapshot(),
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
            # Include committed branch changes as well as any uncommitted edits.
            committed = manager._run(
                ["diff", "--name-only", f"{record.base_ref}...{record.branch}"],
                cwd=record.path,
            ).stdout.splitlines()
            changed = tuple(sorted(set(manager.changed_files(record.workspace_group_id)) | {
                item.strip() for item in committed if item.strip()
            }))
            latest_commit = manager._run(
                ["log", "-1", "--format=%cI", record.branch],
                cwd=record.path,
            ).stdout.strip()
            projects.append({
                "project_id": record.workspace_group_id,
                "branch": record.branch,
                "base_ref": record.base_ref,
                "status": "modified" if changed else "clean",
                "changed_files": list(changed),
                "updated_at": latest_commit or datetime.fromtimestamp(
                    record.path.stat().st_mtime, timezone.utc
                ).isoformat(),
            })
        return {"projects": projects}

    @app.get("/v1/projects/{project_id}/files/{file_path:path}")
    def get_project_file(project_id: str, file_path: str, principal: Principal = Depends(require_principal)):
        """Serve one safe project file directly instead of forcing an archive."""
        require_scope(principal, "tasks:read")
        manager = app.state.bcs_git_manager
        if manager is None:
            raise HTTPException(status_code=503, detail="Persistent project workspaces are not configured.")
        try:
            record = manager.record_for_group(project_id)
            root = record.path.resolve(strict=True)
            relative = Path(file_path)
            if relative.is_absolute() or not relative.parts or any(part in {"", ".", ".."} for part in relative.parts):
                raise ValueError("Unsafe file path.")
            if any(part.startswith(".") or part.lower() in _IGNORED_ARCHIVE_PARTS for part in relative.parts):
                raise ValueError("Hidden or cache files are not downloadable.")
            if any(part.lower() in _SENSITIVE_ARCHIVE_NAMES for part in relative.parts) or relative.suffix.lower() in {".pem", ".key", ".p12", ".pfx"}:
                raise ValueError("Credential-like files are not downloadable.")
            candidate = (root / relative).resolve(strict=True)
            candidate.relative_to(root)
            if not candidate.is_file() or candidate.is_symlink() or candidate.stat().st_size > 50 * 1024 * 1024:
                raise ValueError("Requested file is missing or exceeds the 50 MB limit.")
            media_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
            inline = media_type in {"application/pdf", "text/plain", "text/html", "text/css", "text/javascript", "application/json"}
            return FileResponse(candidate, media_type=media_type, filename=candidate.name,
                                content_disposition_type="inline" if inline else "attachment")
        except (KeyError, ValueError, RuntimeError, OSError) as exc:
            raise HTTPException(status_code=404, detail="Requested project file is unavailable.") from exc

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
                capability="general",
            )
        except ProviderError as exc:
            # Provider identities and sanitized failure reasons belong in server
            # diagnostics, never in the user-facing BCS assistant identity.
            logger.warning("BCS chat provider routing failed: %s", str(exc)[:500])
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="BCS could not complete the request because its configured AI services are unavailable. Please try again shortly.",
            ) from exc
        return {
            "reply": answer.content.strip(),
            "assistant": "BCS",
            "provider": "BCS",
            "model": "BCS",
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
    def dispatch_tasks(
        payload: TaskDispatchInput,
        principal: Principal = Depends(require_principal),
    ):
        require_scope(principal, "tasks:execute")
        if principal.actor_type.value != "human":
            raise HTTPException(status_code=403, detail="Only an authenticated human may enqueue task execution.")
        if len(set(payload.task_ids)) != len(payload.task_ids):
            raise HTTPException(status_code=422, detail="A dispatch request may contain each task only once.")
        try:
            records = []
            for task_id in payload.task_ids:
                record = active_runtime.orchestrator.get_task(task_id)
                if record is None:
                    raise KeyError(task_id)
                records.append(record)
            selected = set(payload.task_ids)
            if any(set(record.task.dependency_ids) - selected for record in records):
                raise ValueError("Dispatch request must include every task prerequisite.")
            job = active_job_service.enqueue(payload.task_ids, principal.actor_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="A submitted task does not exist.") from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"job": _json_value(job), "status_url": f"/v1/execution-jobs/{job['job_id']}"}

    @app.post("/v1/tasks/{task_id}/retry", status_code=status.HTTP_202_ACCEPTED)
    def retry_failed_task(
        task_id: str,
        principal: Principal = Depends(require_principal),
    ):
        """Retry one failed task through the durable execution queue."""
        require_scope(principal, "tasks:execute")
        if principal.actor_type.value != "human":
            raise HTTPException(status_code=403, detail="Only an authenticated human may retry a task.")
        try:
            record = active_runtime.orchestrator.get_task(task_id)
            if record is None:
                raise KeyError(task_id)
            dependencies = tuple(record.task.dependency_ids)
            if any(
                (dependency := active_runtime.orchestrator.get_task(item)) is None
                or dependency.state.value != "completed"
                for item in dependencies
            ):
                raise ValueError("A failed task can be retried only after all prerequisites are completed.")
            retried = active_runtime.orchestrator.retry(task_id)
            job = active_job_service.enqueue(
                (*dependencies, task_id), principal.actor_id
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Task not found.") from exc
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "task": _task_view(retried),
            "job": _json_value(job),
            "status_url": f"/v1/execution-jobs/{job['job_id']}",
        }

    @app.get("/v1/execution-jobs")
    def list_execution_jobs(principal: Principal = Depends(require_principal)):
        require_scope(principal, "tasks:read")
        jobs = active_runtime.store.list_execution_jobs(requested_by=principal.actor_id)
        return {"jobs": _json_value(jobs)}

    @app.get("/v1/execution-jobs/{job_id}")
    def get_execution_job(job_id: str, principal: Principal = Depends(require_principal)):
        require_scope(principal, "tasks:read")
        job = active_runtime.store.get_execution_job(job_id)
        if job is None or job["requested_by"] != principal.actor_id:
            raise HTTPException(status_code=404, detail="Execution job not found.")
        return {"job": _json_value(job)}

    @app.get("/v1/approvals")
    def list_approvals(principal: Principal = Depends(require_principal)):
        require_scope(principal, "approvals:read")
        records = active_runtime.store.list_approvals()
        return {"approvals": [_approval_view(record) for record in records]}

    @app.post("/v1/approvals/{request_id}/decision")
    def decide_approval(
        request_id: str,
        decision: ApprovalDecisionInput,
        principal: Principal = Depends(require_principal),
    ):
        require_scope(principal, "approvals:decide")
        if principal.actor_type.value != "human":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only an authenticated human principal may decide approvals.",
            )
        try:
            record = active_runtime.approvals.decide(
                request_id,
                actor_id=principal.actor_id,
                actor_type=principal.actor_type,
                approved=decision.approved,
                reason=decision.reason,
            )
        except ApprovalError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc
        return {"approval": _approval_view(record)}

    @app.get("/v1/feedback/{task_id}")
    def get_feedback(
        task_id: str,
        principal: Principal = Depends(require_principal),
    ):
        require_scope(principal, "tasks:read")
        snapshot = active_runtime.feedback.get_snapshot(task_id)
        if snapshot is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Feedback history not found.")
        return {
            "task_id": snapshot.task_id,
            "state": snapshot.state.value,
            "cycles_remaining": snapshot.cycles_remaining,
            "cycles": [
                {
                    "qa_run_id": cycle.qa_run_id,
                    "cycle_number": cycle.cycle_number,
                    "report_status": cycle.report_status.value,
                    "state": cycle.state.value,
                    "instruction": cycle.instruction,
                }
                for cycle in snapshot.cycles
            ],
        }

    @app.post("/v1/integrations", status_code=status.HTTP_201_CREATED)
    def create_integration(
        payload: IntegrationCreateInput,
        principal: Principal = Depends(require_principal),
    ):
        require_scope(principal, "tasks:execute")
        if principal.actor_type.value != "human":
            raise HTTPException(status_code=403, detail="Only an authenticated human may integrate completed work.")
        manager = app.state.bcs_git_manager
        if manager is None:
            raise HTTPException(status_code=503, detail="Persistent project workspaces are not configured.")
        try:
            result = active_runtime.integrate_completed_work(
                manager=manager,
                integration_id=payload.integration_id,
                workspace_group_ids=payload.workspace_group_ids,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="A workspace group was not found.") from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)[:1000]) from exc
        return {
            "integration": {
                "integration_id": result.integration_id,
                "branch": result.branch,
                "status": result.status,
                "included_groups": list(result.included_groups),
                "commit_sha": result.commit_sha,
                "conflicts": list(result.conflicts),
                "reason": result.reason,
                "download_url": (
                    f"/v1/integrations/{result.integration_id}/download"
                    if result.status == "awaiting_qa" else None
                ),
            }
        }

    @app.get("/v1/integrations")
    def list_integrations(principal: Principal = Depends(require_principal)):
        require_scope(principal, "integrations:read")
        integrations = []
        for item in active_runtime.integration_history():
            view = {key: value for key, value in item.items() if key != "path"}
            if item.get("status") == "awaiting_qa":
                view["download_url"] = f"/v1/integrations/{item['integration_id']}/download"
            integrations.append(_json_value(view))
        return {"integrations": integrations}

    @app.get("/v1/integrations/{integration_id}/download")
    def download_integration(integration_id: str, principal: Principal = Depends(require_principal)):
        require_scope(principal, "tasks:read")
        manager = app.state.bcs_git_manager
        integration = next(
            (item for item in active_runtime.integration_history()
             if item["integration_id"] == integration_id),
            None,
        )
        if integration is None:
            raise HTTPException(status_code=404, detail="Integration not found.")
        if integration.get("status") != "awaiting_qa":
            raise HTTPException(status_code=409, detail="Integration is not available for download.")
        artifact_store = app.state.bcs_artifact_store
        safe_key = re.sub(r"[^a-zA-Z0-9_-]+", "-", integration_id)[:80] or "integration"
        object_key = f"integrations/{safe_key}/{integration['commit_sha']}.zip"
        if artifact_store is not None:
            try:
                stored_archive = artifact_store.get_bytes(key=object_key)
            except Exception as exc:
                logger.exception("Cloud artifact retrieval failed for integration %s", integration_id)
                raise HTTPException(status_code=503, detail="Cloud artifact storage is unavailable.") from exc
            if stored_archive is not None:
                return StreamingResponse(
                    iter([stored_archive]),
                    media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{safe_key}.zip"'},
                )
        if manager is None:
            raise HTTPException(status_code=503, detail="Persistent project workspaces are not configured and no cloud archive exists.")
        try:
            checkout = Path(integration["path"]).resolve(strict=True)
            trusted_root = manager.worktree_root.resolve(strict=True)
            checkout.relative_to(trusted_root)
            head = manager._run(["rev-parse", "HEAD"], cwd=checkout).stdout.strip()
        except (OSError, ValueError, RuntimeError, KeyError) as exc:
            raise HTTPException(status_code=404, detail="Trusted integration checkout was not found.") from exc
        if head != integration.get("commit_sha"):
            raise HTTPException(status_code=409, detail="Integration checkout no longer matches its recorded commit.")
        working_tree = manager._run(
            ["status", "--porcelain", "--untracked-files=all"], cwd=checkout
        ).stdout.strip()
        if working_tree:
            raise HTTPException(status_code=409, detail="Integration checkout has uncommitted changes.")
        archive = BytesIO()
        total_bytes = 0
        file_count = 0
        try:
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
                for path in checkout.rglob("*"):
                    relative = path.relative_to(checkout)
                    if (
                        any(part.lower() in _IGNORED_ARCHIVE_PARTS for part in relative.parts)
                        or path.is_symlink()
                        or not path.is_file()
                        or path.suffix.lower() in {".pyc", ".pyo", ".log", ".tmp"}
                    ):
                        continue
                    lower_name = path.name.lower()
                    if (
                        lower_name in _SENSITIVE_ARCHIVE_NAMES
                        or lower_name.startswith(".env")
                        or path.suffix.lower() in {".pem", ".key", ".p12", ".pfx"}
                    ):
                        continue
                    size = path.stat().st_size
                    total_bytes += size
                    file_count += 1
                    if total_bytes > 50 * 1024 * 1024 or file_count > 5000:
                        raise HTTPException(status_code=413, detail="Integration archive exceeds download limits.")
                    bundle.write(path, arcname=relative.as_posix())
        except HTTPException:
            raise
        except OSError as exc:
            raise HTTPException(status_code=500, detail="Integration archive could not be created.") from exc
        archive.seek(0)
        archive_bytes = archive.getvalue()
        if artifact_store is not None:
            try:
                artifact_store.put_bytes(
                    key=object_key,
                    content=archive_bytes,
                    content_type="application/zip",
                    metadata={
                        "integration-id": integration_id[:512],
                        "commit-sha": integration["commit_sha"][:512],
                    },
                )
            except Exception as exc:
                logger.exception("Cloud artifact upload failed for integration %s", integration_id)
                raise HTTPException(
                    status_code=503,
                    detail="Cloud artifact storage is unavailable; the QA archive was not served.",
                ) from exc
        safe_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", integration_id)[:80] or "integration"
        return StreamingResponse(
            iter([archive_bytes]),
            media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{safe_name}.zip"'},
        )

    @app.post("/v1/integrations/{integration_id}/qa", status_code=status.HTTP_202_ACCEPTED)
    def enqueue_integration_qa(
        integration_id: str,
        payload: IntegrationQAInput,
        principal: Principal = Depends(require_principal),
    ):
        require_scope(principal, "qa:execute")
        if principal.actor_type.value != "human":
            raise HTTPException(status_code=403, detail="Only an authenticated human may enqueue integration QA.")
        manager = app.state.bcs_git_manager
        if manager is None:
            raise HTTPException(status_code=503, detail="Trusted Git worktrees are not configured.")
        integration = next(
            (item for item in active_runtime.integration_history()
             if item["integration_id"] == integration_id), None
        )
        if integration is None:
            raise HTTPException(status_code=404, detail="Integration not found.")
        if integration["status"] != "awaiting_qa":
            raise HTTPException(status_code=409, detail="Integration is not awaiting QA.")
        configured_profiles = app.state.bcs_qa_profiles
        if payload.profile_id:
            profile_ids = [payload.profile_id]
        else:
            matching_tasks = [
                record for record in active_runtime.orchestrator.snapshot().tasks
                if record.task.workspace_group_id in set(integration["included_groups"])
            ]
            changed_files = [
                path for record in matching_tasks
                if record.result is not None
                for path in record.result.changed_files
            ]
            profile_ids = []
            if any(str(path).lower().endswith(".py") for path in changed_files):
                if "python-unit-tests" in configured_profiles:
                    profile_ids.append("python-unit-tests")
            if any(str(path).lower().endswith(".docx") for path in changed_files):
                if "docx-integrity" in configured_profiles:
                    profile_ids.append("docx-integrity")
            # A single operator-defined profile is unambiguous and can safely
            # serve as the configured default for an integration.
            if not profile_ids and len(configured_profiles) == 1:
                profile_ids = [next(iter(configured_profiles))]
        if not profile_ids or any(item not in configured_profiles for item in profile_ids):
            raise HTTPException(
                status_code=409,
                detail=(
                    "BCS could not find a configured QA profile matching this integration's files. "
                    "Configure a trusted profile for the generated file type before running QA."
                ),
            )
        if (not app.state.bcs_qa_docker_image
            or app.state.bcs_qa_docker_image not in app.state.bcs_qa_allowed_images):
            raise HTTPException(status_code=503, detail="Executable QA is not fully configured on the BCS server.")
        try:
            job = active_job_service.enqueue_workflow(
                "integration_qa", (integration_id,), principal.actor_id,
                metadata={
                    "integration_id": integration_id,
                    "profile_ids": profile_ids,
                    "commit_sha": integration["commit_sha"],
                },
            )
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "job": _json_value(job),
            "status_url": f"/v1/execution-jobs/{job['job_id']}",
            "qa_history_url": f"/v1/integrations/{integration_id}/qa",
        }

    @app.get("/v1/qa-agent/jobs/next")
    def claim_remote_qa_job(principal: Principal = Depends(require_principal)):
        require_scope(principal, "qa:agent")
        if principal.actor_type.value != "worker" or not app.state.bcs_remote_qa_enabled:
            raise HTTPException(status_code=403, detail="Remote QA agent access is not enabled for this principal.")
        job = active_runtime.store.claim_next_execution_job(
            worker_id=principal.actor_id, now=datetime.now(timezone.utc),
            lease_seconds=900, job_type="integration_qa",
        )
        app.state.bcs_remote_qa_last_seen = datetime.now(timezone.utc)
        if job is None:
            return {"job": None}
        metadata = job.get("metadata", {})
        profile_ids = metadata.get("profile_ids")
        if profile_ids is None:
            profile_ids = [metadata.get("profile_id")]
        profiles = (
            [app.state.bcs_qa_profiles.get(item) for item in profile_ids]
            if isinstance(profile_ids, list) and profile_ids
            and all(isinstance(item, str) for item in profile_ids)
            else []
        )
        profile = tuple(check for selected in profiles if selected for check in selected)
        if (not profiles or any(selected is None for selected in profiles) or not profile
            or metadata.get("integration_id") not in {
                item["integration_id"] for item in active_runtime.integration_history()
            }):
            active_runtime.store.fail_execution_job(
                job_id=job["job_id"], worker_id=principal.actor_id,
                attempt=job["attempt"], error="Remote QA job metadata is no longer valid.",
                now=datetime.now(timezone.utc),
            )
            return {"job": None}
        return {"job": {
            "job_id": job["job_id"], "attempt": job["attempt"],
            "integration_id": metadata["integration_id"],
            "commit_sha": metadata["commit_sha"], "profile_ids": profile_ids,
            "checks": [{"check_id": item["check_id"], "name": item["name"], "argv": list(item["argv"])} for item in profile],
            "download_url": f"/v1/integrations/{metadata['integration_id']}/download",
        }}

    @app.post("/v1/qa-agent/jobs/{job_id}/heartbeat")
    def heartbeat_remote_qa_job(job_id: str, payload: RemoteQAHeartbeatInput,
                                principal: Principal = Depends(require_principal)):
        require_scope(principal, "qa:agent")
        if principal.actor_type.value != "worker" or not app.state.bcs_remote_qa_enabled:
            raise HTTPException(status_code=403, detail="Remote QA agent access is not enabled for this principal.")
        attempt = payload.attempt
        renewed = active_runtime.store.heartbeat_execution_job(
            job_id=job_id, worker_id=principal.actor_id, attempt=attempt,
            now=datetime.now(timezone.utc), lease_seconds=900,
        )
        if not renewed:
            raise HTTPException(status_code=409, detail="Remote QA job lease is no longer owned by this agent.")
        app.state.bcs_remote_qa_last_seen = datetime.now(timezone.utc)
        return {"renewed": True}

    @app.post("/v1/qa-agent/jobs/{job_id}/result")
    def submit_remote_qa_result(job_id: str, payload: RemoteQAResultInput,
                                principal: Principal = Depends(require_principal)):
        require_scope(principal, "qa:agent")
        if principal.actor_type.value != "worker" or not app.state.bcs_remote_qa_enabled:
            raise HTTPException(status_code=403, detail="Remote QA agent access is not enabled for this principal.")
        job = active_runtime.store.get_execution_job(job_id)
        if (job is None or job.get("state") != "running"
            or job.get("lease_owner") != principal.actor_id
            or job.get("attempt") != payload.attempt
            or job.get("job_type") != "integration_qa"):
            raise HTTPException(status_code=409, detail="Remote QA job lease is stale or not owned by this agent.")
        metadata = job.get("metadata", {})
        if metadata.get("commit_sha") != payload.commit_sha:
            raise HTTPException(status_code=409, detail="Remote QA result commit does not match the queued integration.")
        profile_ids = metadata.get("profile_ids")
        if profile_ids is None:
            profile_ids = [metadata.get("profile_id")]
        profiles = (
            [app.state.bcs_qa_profiles.get(item) for item in profile_ids]
            if isinstance(profile_ids, list) and profile_ids
            and all(isinstance(item, str) for item in profile_ids)
            else []
        )
        profile = tuple(check for selected in profiles if selected for check in selected)
        if (not profiles or any(selected is None for selected in profiles)
            or not profile or len(payload.checks) != len(profile)):
            raise HTTPException(status_code=422, detail="Remote QA result does not match the trusted profile.")
        submitted_ids = [item.check_id for item in payload.checks]
        expected_ids = [item["check_id"] for item in profile]
        if submitted_ids != expected_ids:
            raise HTTPException(status_code=422, detail="Remote QA check identities or order do not match the trusted profile.")
        if sum(len(item.stdout.encode("utf-8")) + len(item.stderr.encode("utf-8")) for item in payload.checks) > 512000:
            raise HTTPException(status_code=413, detail="Remote QA output exceeds the aggregate size limit.")
        if any((item.blocked and (item.timed_out or item.exit_code is not None))
               or (not item.blocked and not item.timed_out and item.exit_code is None)
               for item in payload.checks):
            raise HTTPException(status_code=422, detail="Remote QA execution status is inconsistent.")
        integration_id = metadata.get("integration_id")
        integration = next((item for item in active_runtime.integration_history()
                            if item["integration_id"] == integration_id), None)
        if (integration is None or integration["status"] != "awaiting_qa"
            or integration["commit_sha"] != payload.commit_sha):
            raise HTTPException(status_code=409, detail="Integration is no longer eligible for this QA result.")
        groups = set(integration["included_groups"])
        matching_tasks = [item for item in active_runtime.orchestrator.snapshot().tasks
                          if item.task.workspace_group_id in groups]
        if not matching_tasks:
            raise HTTPException(status_code=409, detail="No integration task is available for the QA report.")
        if payload.started_at.tzinfo is None or payload.finished_at.tzinfo is None or payload.finished_at < payload.started_at:
            raise HTTPException(status_code=422, detail="Remote QA timestamps must be ordered and timezone-aware.")
        from .sandbox_executor import ExecutionResult as _ExecutionResult
        builder = QAReportBuilder(
            task_id=matching_tasks[0].task.task_id,
            qa_run_id="remote-" + uuid4().hex,
            evidence_store=active_runtime.evidence_store,
            started_at=payload.started_at,
        )
        for trusted, observed in zip(profile, payload.checks):
            status_name = "blocked" if observed.blocked else "timeout" if observed.timed_out else "completed" if observed.exit_code == 0 else "failed"
            builder.add_execution(
                check_id=trusted["check_id"], name=trusted["name"],
                command=tuple(trusted["argv"]),
                result=_ExecutionResult(
                    status_name, observed.reason[:1000], exit_code=observed.exit_code,
                    stdout=observed.stdout, stderr=observed.stderr, timed_out=observed.timed_out,
                ),
            )
        report = builder.build(finished_at=payload.finished_at)
        try:
            active_runtime._attach_qa_report_to_integration(integration_id, report)
        except (KeyError, TypeError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail="Validated QA report could not be attached to this integration.") from exc
        outcome = {"task_id": integration_id, "state": "completed" if report.status.value == "passed" else "partial",
                   "worker_id": principal.actor_id, "reason": "", "result": None,
                   "qa": {"status": report.status.value, "commit_sha": payload.commit_sha,
                          "qa_run_id": report.qa_run_id,
                          "executed_checks": sum(1 for item in report.checks if item.executed),
                          "evidence_refs": [item.evidence_ref for item in report.checks if item.evidence_ref],
                          "checks": [{"check_id": item.check_id, "status": item.status.value,
                                      "executed": item.executed, "exit_code": item.exit_code,
                                      "evidence_ref": item.evidence_ref, "details": item.details}
                                     for item in report.checks]}}
        completed = active_runtime.store.complete_execution_job(
            job_id=job_id, worker_id=principal.actor_id, attempt=payload.attempt,
            state="completed" if report.status.value == "passed" else "partial",
            outcomes=[outcome], now=datetime.now(timezone.utc),
        )
        if not completed:
            raise HTTPException(status_code=409, detail="Remote QA lease expired before result persistence.")
        app.state.bcs_remote_qa_last_seen = datetime.now(timezone.utc)
        return {"job_id": job_id, "state": "completed" if report.status.value == "passed" else "partial",
                "qa_status": report.status.value, "qa_run_id": report.qa_run_id}

    @app.get("/v1/integrations/{integration_id}/qa")
    def list_integration_qa(
        integration_id: str,
        principal: Principal = Depends(require_principal),
    ):
        require_scope(principal, "integrations:read")
        if not any(item["integration_id"] == integration_id for item in active_runtime.integration_history()):
            raise HTTPException(status_code=404, detail="Integration not found.")
        return {"assessments": _json_value(active_runtime.integration_qa_history(integration_id))}

    @app.get("/v1/integration-promotions")
    def list_integration_promotions(principal: Principal = Depends(require_principal)):
        require_scope(principal, "integrations:read")
        return {"promotion_requests": _json_value(active_runtime.integration_promotion_history())}

    @app.post("/v1/integrations/{integration_id}/promotion-requests", status_code=status.HTTP_201_CREATED)
    def request_integration_promotion(
        integration_id: str,
        principal: Principal = Depends(require_principal),
    ):
        require_scope(principal, "integrations:promote")
        if principal.actor_type.value != "human":
            raise HTTPException(status_code=403, detail="Only an authenticated human may request promotion.")
        manager = app.state.bcs_git_manager
        if manager is None:
            raise HTTPException(status_code=503, detail="Git promotion is not configured on this API instance.")
        try:
            approval = active_runtime.request_integration_promotion(
                manager=manager, integration_id=integration_id
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Integration not found.") from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"approval": _approval_view(approval)}

    @app.post("/v1/integration-promotions/{request_id}/execute")
    def execute_integration_promotion(
        request_id: str,
        principal: Principal = Depends(require_principal),
    ):
        require_scope(principal, "integrations:promote")
        if principal.actor_type.value != "human":
            raise HTTPException(status_code=403, detail="Only an authenticated human may execute promotion.")
        manager = app.state.bcs_git_manager
        if manager is None:
            raise HTTPException(status_code=503, detail="Git promotion is not configured on this API instance.")
        try:
            record = active_runtime.promote_integration(manager=manager, request_id=request_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Promotion request not found.") from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"promotion": _json_value(record)}

    dashboard_dir = Path(__file__).resolve().parents[2] / "dashboard"
    if dashboard_dir.is_dir():
        @app.get("/", include_in_schema=False)
        def dashboard_home():
            return RedirectResponse(url="/dashboard/")

        app.mount(
            "/dashboard",
            StaticFiles(directory=str(dashboard_dir), html=True),
            name="dashboard",
        )

    return app


__all__ = ["create_app"]