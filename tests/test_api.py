"""HTTP API tests: authentication, scopes and approval identity boundaries."""
import hashlib
import os
import sys
import tempfile
import time
import subprocess
import zipfile
from io import BytesIO
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bcs.api import create_app, _git_manager_from_environment, _qa_profiles_from_environment
from bcs.git_worktrees import GitWorktreeManager
from bcs.approvals import ActorType
from bcs.orchestrator import WorkerResult, WorkerResultStatus
from bcs.auth import Principal, TokenAuthenticator
from bcs.policy import ToolRequest, OperatingMode
from bcs.providers import ProviderError, ProviderResponse
from bcs.workspace import Workspace
from bcs.runtime import create_runtime


class BCSAPITests(unittest.TestCase):
    def setUp(self):
        self.runtime = create_runtime(database_path=":memory:")
        self.human_token = "human-test-secret"
        self.worker_token = "worker-test-secret"
        self.human = Principal(
            "owner-configured", ActorType.HUMAN,
            frozenset({"tasks:read", "tasks:create", "approvals:read", "approvals:decide", "integrations:read", "integrations:promote", "tasks:execute", "qa:execute"}),
        )
        self.worker = Principal(
            "worker-configured", ActorType.WORKER,
            frozenset({"tasks:read", "approvals:read", "approvals:decide", "integrations:read", "integrations:promote", "tasks:execute", "qa:execute"}),
        )
        auth = TokenAuthenticator({
            hashlib.sha256(self.human_token.encode()).hexdigest(): self.human,
            hashlib.sha256(self.worker_token.encode()).hexdigest(): self.worker,
        })
        self.client = TestClient(create_app(runtime=self.runtime, authenticator=auth))

    def tearDown(self):
        self.client.app.state.bcs_execution_jobs.stop(timeout=2)
        self.client.close()
        self.runtime.close()

    def test_dashboard_is_served_by_the_control_api(self):
        home = self.client.get("/", follow_redirects=False)
        self.assertEqual(home.status_code, 307)
        self.assertEqual(home.headers["location"], "/dashboard/")
        page = self.client.get("/dashboard/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("BCS", page.text)
        script = self.client.get("/dashboard/app.js")
        self.assertEqual(script.status_code, 200)
        self.assertIn("/v1/builds", script.text)
        self.assertIn("build-history", script.text)
        self.assertIn("Select a previous build", script.text)

    def test_health_is_available_without_credentials(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "ok")
        self.assertEqual(response.json()["artifact_storage"], "not_configured")

    def test_provider_health_diagnostics_require_authentication(self):
        denied = self.client.get("/v1/providers/health")
        self.assertEqual(denied.status_code, 401)
        response = self.client.get(
            "/v1/providers/health",
            headers={"Authorization": f"Bearer {self.human_token}"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["assistant"], "BCS")
        self.assertIsInstance(response.json()["providers"], list)

    def test_human_can_ask_general_question_without_build_planning(self):
        self.runtime.providers.complete = lambda messages, **kwargs: ProviderResponse(
            "fake", "fake-model", "It is currently 10:30 PM in South Africa."
        )
        response = self.client.post(
            "/v1/chat",
            headers={"Authorization": f"Bearer {self.human_token}"},
            json={"message": "What time is it in South Africa?"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("10:30 PM", response.json()["reply"])
        self.assertEqual(response.json()["assistant"], "BCS")
        self.assertEqual(response.json()["provider"], "BCS")
        self.assertEqual(response.json()["model"], "BCS")

    def test_chat_provider_failures_stay_out_of_user_facing_identity(self):
        def fail_provider(*args, **kwargs):
            raise ProviderError("cloud: HTTP 401 | groq: HTTP 429")

        self.runtime.providers.complete = fail_provider
        response = self.client.post(
            "/v1/chat",
            headers={"Authorization": f"Bearer {self.human_token}"},
            json={"message": "Please help."},
        )
        self.assertEqual(response.status_code, 503)
        detail = response.json()["detail"]
        self.assertIn("BCS", detail)
        self.assertNotIn("cloud", detail)
        self.assertNotIn("groq", detail)

    def test_generated_projects_are_listed_and_downloadable(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            repo = base / "repo"
            repo.mkdir()
            def git(*args):
                return subprocess.run(
                    ["git", *args], cwd=repo, check=True,
                    capture_output=True, text=True,
                )
            git("init", "-b", "development")
            git("config", "user.name", "BCS tests")
            git("config", "user.email", "bcs-tests@example.invalid")
            (repo / "README.md").write_text("base\\n", encoding="utf-8")
            git("add", "README.md")
            git("commit", "-m", "initial")
            manager = GitWorktreeManager(
                repository_root=repo, worktree_root=base / "worktrees",
            )
            workspace = manager.workspace_for_group("dashboard-project")
            (workspace.root / "app.py").write_text("print('hello')\\n", encoding="utf-8")
            self.client.app.state.bcs_git_manager = manager
            headers = {"Authorization": f"Bearer {self.human_token}"}
            listing = self.client.get("/v1/projects", headers=headers)
            self.assertEqual(listing.status_code, 200)
            self.assertEqual(listing.json()["projects"][0]["project_id"], "dashboard-project")
            archive = self.client.get(
                "/v1/projects/dashboard-project/download", headers=headers,
            )
            self.assertEqual(archive.status_code, 200)
            with zipfile.ZipFile(BytesIO(archive.content)) as bundle:
                self.assertEqual(bundle.read("app.py"), b"print('hello')\\n")
                self.assertNotIn(".git/config", bundle.namelist())

    def test_human_can_create_task_but_worker_cannot(self):
        created = self.client.post(
            "/v1/tasks",
            headers={"Authorization": f"Bearer {self.human_token}"},
            json={
                "objective": "Build the requested app and preserve its behavior.",
                "acceptance_criteria": ["Registration works", "QA verifies the flow"],
            },
        )
        self.assertEqual(created.status_code, 201)
        task = created.json()["task"]
        self.assertEqual(task["state"], "queued")
        self.assertIn("preserve its behavior", task["task"]["objective"])

        denied = self.client.post(
            "/v1/tasks",
            headers={"Authorization": f"Bearer {self.worker_token}"},
            json={"objective": "Worker attempts to create an owner task."},
        )
        self.assertEqual(denied.status_code, 403)

    def test_protected_endpoint_requires_bearer_token(self):
        response = self.client.get("/v1/tasks")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers["www-authenticate"], "Bearer")

    def test_protected_endpoint_enforces_scopes(self):
        response = self.client.get(
            "/v1/tasks", headers={"Authorization": f"Bearer {self.worker_token}"}
        )
        self.assertEqual(response.status_code, 200)
        denied = self.client.get(
            "/v1/approvals",
            headers={"Authorization": f"Bearer {self.worker_token}"},
        )
        self.assertEqual(denied.status_code, 200)

        no_scope = Principal("read-only", ActorType.HUMAN, frozenset({"tasks:read"}))
        digest = hashlib.sha256(b"read-only-token").hexdigest()
        self.client.app.state.bcs_authenticator = TokenAuthenticator({digest: no_scope})
        denied = self.client.get(
            "/v1/approvals", headers={"Authorization": "Bearer read-only-token"}
        )
        self.assertEqual(denied.status_code, 403)

    def test_only_configured_human_identity_can_decide_approval(self):
        request = ToolRequest(
            request_id="approval-1", task_id="task-1", worker_id="worker-1",
            workspace_id="workspace-1", capability="release.deploy",
            arguments={"target": "staging"},
        )
        self.runtime.approvals.submit(request)

        worker_response = self.client.post(
            "/v1/approvals/approval-1/decision",
            headers={"Authorization": f"Bearer {self.worker_token}"},
            json={"approved": True, "reason": "worker claims owner approved"},
        )
        self.assertEqual(worker_response.status_code, 403)
        self.assertEqual(self.runtime.approvals.get("approval-1").status.value, "pending")

        human_response = self.client.post(
            "/v1/approvals/approval-1/decision",
            headers={"Authorization": f"Bearer {self.human_token}"},
            json={"approved": True, "reason": "Owner review"},
        )
        self.assertEqual(human_response.status_code, 200)
        self.assertEqual(human_response.json()["approval"]["decided_by"], "owner-configured")

    def test_integration_history_requires_authentication_and_scope(self):
        missing = self.client.get("/v1/integrations")
        self.assertEqual(missing.status_code, 401)
        allowed = self.client.get(
            "/v1/integrations", headers={"Authorization": f"Bearer {self.human_token}"}
        )
        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(allowed.json(), {"integrations": []})

        integration = {
            "integration_id": "integration-safe",
            "status": "awaiting_qa",
            "path": "E:\\private\\worktrees\\integration-safe",
            "branch": "bcs/integration/integration-safe",
        }
        with patch.object(self.runtime, "integration_history", return_value=[integration]):
            app = create_app(
                runtime=self.runtime,
                authenticator=self.client.app.state.bcs_authenticator,
                git_manager=object(),
            )
            with TestClient(app) as client:
                listed = client.get(
                    "/v1/integrations",
                    headers={"Authorization": f"Bearer {self.human_token}"},
                )
        self.assertEqual(listed.status_code, 200)
        self.assertNotIn("path", listed.json()["integrations"][0])
        self.assertEqual(
            listed.json()["integrations"][0]["download_url"],
            "/v1/integrations/integration-safe/download",
        )

    def test_human_can_create_isolated_integration(self):
        manager = object()
        result = SimpleNamespace(
            integration_id="integration-test",
            branch="bcs/integration/test",
            status="awaiting_qa",
            included_groups=("group-a",),
            commit_sha="a" * 40,
            conflicts=(),
            reason="Integrated on an isolated branch.",
        )
        with patch.object(self.runtime, "integrate_completed_work", return_value=result) as integrate:
            app = create_app(
                runtime=self.runtime,
                authenticator=self.client.app.state.bcs_authenticator,
                git_manager=manager,
            )
            with TestClient(app) as client:
                response = client.post(
                    "/v1/integrations",
                    headers={"Authorization": f"Bearer {self.human_token}"},
                    json={
                        "integration_id": "integration-test",
                        "workspace_group_ids": ["group-a"],
                    },
                )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["integration"]["status"], "awaiting_qa")
        self.assertEqual(
            response.json()["integration"]["download_url"],
            "/v1/integrations/integration-test/download",
        )
        integrate.assert_called_once()
        self.assertEqual(integrate.call_args.kwargs["workspace_group_ids"], ["group-a"])

    def test_successful_qa_workflow_automatically_integrates_completed_work(self):
        integration = SimpleNamespace(
            integration_id="build-job-test",
            branch="bcs/integration/build-job-test",
            status="awaiting_qa",
            included_groups=("group-a",),
            commit_sha="c" * 40,
            conflicts=(),
            reason="Integrated.",
        )
        snapshot = SimpleNamespace(tasks=[
            SimpleNamespace(task=SimpleNamespace(
                task_id="task-a", workspace_group_id="group-a"
            )),
            SimpleNamespace(task=SimpleNamespace(
                task_id="task-requirements", workspace_group_id="group-requirements"
            )),
            SimpleNamespace(task=SimpleNamespace(
                task_id="task-qa", workspace_group_id="group-qa"
            )),
        ])
        self.runtime.orchestrator.create_task(
            task_id="task-a", objective="Create Sakhile DOCX",
            acceptance_criteria=("Sakhile is the heading.",), role="builder",
        )
        with patch.object(self.runtime.providers, "provider_ids", return_value=("fake",)):
            with patch.object(self.runtime, "create_qa_supervisor", return_value=object()):
                with patch.object(
                    self.runtime,
                    "execute_plan_with_qa",
                    return_value=[
                        {
                            "task_id": "task-a",
                            "state": "completed",
                            "result": {"changed_files": ["Sakhile_Document.docx"]},
                            "qa": {"status": "source_review_complete"},
                        },
                        {
                            "task_id": "task-requirements",
                            "state": "completed",
                            "result": {"changed_files": []},
                            "qa": {"status": "not_applicable"},
                        },
                        {
                            "task_id": "task-qa",
                            "state": "completed",
                            "result": {"changed_files": []},
                            "qa": {"status": "not_applicable"},
                        },
                    ],
                ):
                    with patch.object(
                        self.runtime.orchestrator, "snapshot", return_value=snapshot
                    ):
                        with patch.object(
                            self.runtime, "integrate_completed_work", return_value=integration
                        ) as integrate:
                            assessment = {
                                "status": "passed",
                                "commit_sha": "c" * 40,
                                "qa_run_id": "qa-run-test",
                                "executed_check_count": 1,
                                "evidence_refs": ("ev-docx",),
                                "checks": ({"check_id": "docx-integrity", "status": "passed"},),
                            }
                            with patch.object(
                                self.runtime, "run_executable_qa",
                                return_value=SimpleNamespace(
                                    status=SimpleNamespace(value="passed"), checks=[]
                                ),
                            ) as package_docx:
                                with patch.object(
                                    self.runtime, "run_integration_qa", return_value=None
                                ) as run_qa:
                                    with patch.object(
                                        self.runtime, "integration_qa_history", return_value=[assessment]
                                    ):
                                        with patch.dict("os.environ", {
                                            "BCS_QA_PROFILES_JSON": (
                                                '{"docx-integrity":[{"check_id":"docx-integrity",'
                                                '"name":"DOCX integrity","argv":["python",'
                                                '"/opt/bcs/qa_scripts/docx_integrity.py","/workspace"]}]}'
                                            ),
                                            "BCS_QA_DOCKER_IMAGE": "bcs-qa-python:3.14",
                                            "BCS_QA_ALLOWED_IMAGES": "bcs-qa-python:3.14",
                                            "BCS_QA_ALLOWED_EXECUTABLES": "python",
                                            "BCS_QA_MODE": "autonomous",
                                        }):
                                            app = create_app(
                                                runtime=self.runtime,
                                                authenticator=self.client.app.state.bcs_authenticator,
                                                git_manager=SimpleNamespace(workspace_for_task=lambda task: None),
                                            )
                                            outcomes = app.state.bcs_execution_jobs.execution_handler({
                                                "job_type": "tasks",
                                                "task_ids": ["task-a"],
                                                "job_id": "job-test",
                                            })
                            package_docx.assert_called_once()
                            run_qa.assert_called_once()
        self.assertEqual(outcomes[-1]["worker_id"], "git-integration")
        self.assertEqual(outcomes[-1]["state"], "completed")
        self.assertEqual(outcomes[-1]["qa"]["status"], "passed")
        self.assertEqual(outcomes[-1]["qa"]["executed_checks"], 1)
        self.assertEqual(
            outcomes[-1]["result"]["download_url"],
            "/v1/integrations/build-job-test/download",
        )
        integrate.assert_called_once_with(
            manager=app.state.bcs_git_manager,
            integration_id="build-job-test",
            workspace_group_ids=["group-a"],
        )

    def test_build_automatically_queues_remote_qa_instead_of_running_railway_docker(self):
        integration = SimpleNamespace(
            integration_id="build-job-remote-qa",
            branch="bcs/integration/remote-qa",
            status="awaiting_qa",
            included_groups=("group-a",),
            commit_sha="d" * 40,
            conflicts=(),
            reason="Integrated.",
        )
        snapshot = SimpleNamespace(tasks=[
            SimpleNamespace(task=SimpleNamespace(
                task_id="task-remote", workspace_group_id="group-a"
            )),
        ])
        self.runtime.orchestrator.create_task(
            task_id="task-remote", objective="Create a Python utility",
            acceptance_criteria=("Include unit tests.",), role="builder",
        )
        env = {
            "BCS_QA_REMOTE_AGENT_ENABLED": "true",
            "BCS_QA_PROFILES_JSON": (
                '{"python-unit-tests":[{"check_id":"pytest","name":"Python tests",'
                '"argv":["python","-B","-m","pytest","-q"]}]}'
            ),
            "BCS_QA_ALLOWED_EXECUTABLES": "python",
            "BCS_QA_DOCKER_IMAGE": "bcs-qa-python:3.14",
            "BCS_QA_ALLOWED_IMAGES": "bcs-qa-python:3.14",
        }
        with patch.object(self.runtime.providers, "provider_ids", return_value=("fake",)):
            with patch.object(self.runtime, "create_qa_supervisor", return_value=object()):
                with patch.object(self.runtime, "execute_plan_with_qa", return_value=[{
                    "task_id": "task-remote",
                    "state": "completed",
                    "result": {"changed_files": ["app.py", "tests/test_app.py"]},
                    "qa": {"status": "source_review_complete"},
                }]):
                    with patch.object(self.runtime.orchestrator, "snapshot", return_value=snapshot):
                        with patch.object(self.runtime, "integrate_completed_work", return_value=integration):
                            with patch.object(self.runtime, "run_integration_qa") as local_qa:
                                with patch.dict(os.environ, env, clear=False):
                                    app = create_app(
                                        runtime=self.runtime,
                                        authenticator=self.client.app.state.bcs_authenticator,
                                        git_manager=SimpleNamespace(
                                            workspace_for_task=lambda task: None,
                                        ),
                                    )
                                    try:
                                        outcomes = app.state.bcs_execution_jobs.execution_handler({
                                            "job_id": "build-job-parent",
                                            "job_type": "build_request",
                                            "task_ids": ["task-remote"],
                                            "requested_by": "owner-configured",
                                            "attempt": 1,
                                            "metadata": {"objective": "Create a Python utility"},
                                        })
                                        queued = self.runtime.store.list_execution_jobs(
                                            requested_by="owner-configured"
                                        )
                                    finally:
                                        app.state.bcs_execution_jobs.stop(timeout=2)
        local_qa.assert_not_called()
        self.assertEqual(outcomes[-1]["qa"]["status"], "queued_remote")
        self.assertIn("qa_job_id", outcomes[-1]["qa"])
        remote_jobs = [item for item in queued if item["job_type"] == "integration_qa"]
        self.assertEqual(len(remote_jobs), 1)
        self.assertEqual(remote_jobs[0]["state"], "queued")
        self.assertEqual(remote_jobs[0]["metadata"]["integration_id"], integration.integration_id)
        self.assertEqual(remote_jobs[0]["metadata"]["commit_sha"], integration.commit_sha)
        self.assertEqual(remote_jobs[0]["metadata"]["profile_ids"], ["python-unit-tests"])

    def test_worker_cannot_create_integration(self):
        app = create_app(
            runtime=self.runtime,
            authenticator=self.client.app.state.bcs_authenticator,
            git_manager=object(),
        )
        with TestClient(app) as client:
            response = client.post(
                "/v1/integrations",
                headers={"Authorization": f"Bearer {self.worker_token}"},
                json={"integration_id": "integration-test", "workspace_group_ids": ["group-a"]},
            )
        self.assertEqual(response.status_code, 403)

    def test_integration_download_is_confined_and_excludes_secrets(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            worktrees = root / "worktrees"
            checkout = worktrees / "integration-test"
            checkout.mkdir(parents=True)
            (checkout / "README.md").write_text("generated project", encoding="utf-8")
            (checkout / ".env").write_text("SECRET=value", encoding="utf-8")
            def fake_git(args, cwd=None):
                output = "b" * 40 + chr(10) if args[0] == "rev-parse" else ""
                return SimpleNamespace(stdout=output)

            manager = SimpleNamespace(worktree_root=worktrees, _run=fake_git)
            integration = {
                "integration_id": "integration-test",
                "path": str(checkout),
                "status": "awaiting_qa",
                "commit_sha": "b" * 40,
            }
            class FakeArtifactStore:
                def __init__(self):
                    self.uploads = []

                def put_bytes(self, **kwargs):
                    self.uploads.append(kwargs)
                    return kwargs["key"]

                def get_bytes(self, **kwargs):
                    return None

            artifact_store = FakeArtifactStore()
            with patch.object(self.runtime, "integration_history", return_value=[integration]):
                app = create_app(
                    runtime=self.runtime,
                    authenticator=self.client.app.state.bcs_authenticator,
                    git_manager=manager,
                    artifact_store=artifact_store,
                )
                with TestClient(app) as client:
                    response = client.get(
                        "/v1/integrations/integration-test/download",
                        headers={"Authorization": f"Bearer {self.human_token}"},
                    )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(artifact_store.uploads), 1)
            self.assertEqual(
                artifact_store.uploads[0]["key"],
                "integrations/integration-test/" + ("b" * 40) + ".zip",
            )
            with zipfile.ZipFile(BytesIO(response.content)) as archive:
                self.assertIn("README.md", archive.namelist())
                self.assertNotIn(".env", archive.namelist())

    def test_integration_download_recovers_from_r2_without_local_worktree(self):
        class StoredArtifact:
            def get_bytes(self, **kwargs):
                return b"durable-zip"

        integration = {
            "integration_id": "integration-restored",
            "status": "awaiting_qa",
            "commit_sha": "d" * 40,
        }
        with patch.object(self.runtime, "integration_history", return_value=[integration]):
            app = create_app(
                runtime=self.runtime,
                authenticator=self.client.app.state.bcs_authenticator,
                git_manager=None,
                artifact_store=StoredArtifact(),
            )
            with TestClient(app) as client:
                response = client.get(
                    "/v1/integrations/integration-restored/download",
                    headers={"Authorization": f"Bearer {self.human_token}"},
                )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"durable-zip")

    def test_promotion_api_requires_human_and_trusted_server_git_manager(self):
        worker = self.client.post(
            "/v1/integrations/example/promotion-requests",
            headers={"Authorization": f"Bearer {self.worker_token}"},
        )
        self.assertEqual(worker.status_code, 403)
        human_without_manager = self.client.post(
            "/v1/integrations/example/promotion-requests",
            headers={"Authorization": f"Bearer {self.human_token}"},
        )
        self.assertEqual(human_without_manager.status_code, 503)

    def test_human_can_dispatch_model_worker_and_worker_cannot_start_execution(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            self.runtime.providers.complete = lambda messages, **kwargs: ProviderResponse(
                "test", "test-model",
                '{"summary":"Created module","edits":[{"path":"module.py","content":"VALUE = 7\\n"}],"blockers":[]}',
            )
            self.runtime.register_model_worker(
                worker_id="builder-api-test",
                role="builder",
                workspace_factory=lambda task: Workspace("workspace-api-test", root),
                mode=OperatingMode.AUTONOMOUS,
            )
            created = self.client.post(
                "/v1/tasks",
                headers={"Authorization": f"Bearer {self.human_token}"},
                json={"objective": "Create a module exposing VALUE."},
            )
            task_id = created.json()["task"]["task"]["task_id"]
            denied = self.client.post(
                "/v1/tasks/dispatch",
                headers={"Authorization": f"Bearer {self.worker_token}"},
                json={"task_ids": [task_id]},
            )
            self.assertEqual(denied.status_code, 403)
            dispatched = self.client.post(
                "/v1/tasks/dispatch",
                headers={"Authorization": f"Bearer {self.human_token}"},
                json={"task_ids": [task_id]},
            )
            self.assertEqual(dispatched.status_code, 202)
            job_id = dispatched.json()["job"]["job_id"]
            self.assertEqual(dispatched.json()["job"]["state"], "queued")
            deadline = time.monotonic() + 5
            status_response = self.client.get(
                f"/v1/execution-jobs/{job_id}",
                headers={"Authorization": f"Bearer {self.human_token}"},
            )
            while status_response.status_code == 200 and status_response.json()["job"]["state"] in {"queued", "running"} and time.monotonic() < deadline:
                time.sleep(0.05)
                status_response = self.client.get(
                    f"/v1/execution-jobs/{job_id}",
                    headers={"Authorization": f"Bearer {self.human_token}"},
                )
            self.assertEqual(status_response.status_code, 200)
            self.assertEqual(status_response.json()["job"]["state"], "completed")
            self.assertEqual((root / "module.py").read_text(), "VALUE = 7\n")
            other_owner = Principal("other-human", ActorType.HUMAN, frozenset({"tasks:read"}))
            digest = hashlib.sha256(b"other-owner-token").hexdigest()
            self.client.app.state.bcs_authenticator = TokenAuthenticator({digest: other_owner})
            hidden = self.client.get(
                f"/v1/execution-jobs/{job_id}",
                headers={"Authorization": "Bearer other-owner-token"},
            )
            self.assertEqual(hidden.status_code, 404)


    def test_human_can_retry_failed_task_through_durable_queue(self):
        calls = {"count": 0}

        def flaky_builder(task):
            calls["count"] += 1
            if calls["count"] == 1:
                return WorkerResult(WorkerResultStatus.ERROR, "Temporary provider outage.")
            return WorkerResult(
                WorkerResultStatus.COMPLETED,
                "Recovered and completed the task.",
                changed_files=("recovered.py",),
            )

        self.runtime.orchestrator.register_worker(
            worker_id="retry-builder", role="builder", handler=flaky_builder,
        )
        record = self.runtime.orchestrator.create_task(
            task_id="retryable-task", objective="Create a recoverable module.",
            acceptance_criteria=("The module is created.",),
        )
        first = self.runtime.orchestrator.dispatch(record.task.task_id)
        self.assertEqual(first.state.value, "failed")

        denied = self.client.post(
            "/v1/tasks/retryable-task/retry",
            headers={"Authorization": f"Bearer {self.worker_token}"},
        )
        self.assertEqual(denied.status_code, 403)

        retried = self.client.post(
            "/v1/tasks/retryable-task/retry",
            headers={"Authorization": f"Bearer {self.human_token}"},
        )
        self.assertEqual(retried.status_code, 202)
        self.assertEqual(retried.json()["task"]["state"], "queued")
        job_id = retried.json()["job"]["job_id"]
        deadline = time.monotonic() + 5
        status_response = self.client.get(
            f"/v1/execution-jobs/{job_id}",
            headers={"Authorization": f"Bearer {self.human_token}"},
        )
        while (
            status_response.status_code == 200
            and status_response.json()["job"]["state"] in {"queued", "running"}
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
            status_response = self.client.get(
                f"/v1/execution-jobs/{job_id}",
                headers={"Authorization": f"Bearer {self.human_token}"},
            )
        self.assertEqual(status_response.status_code, 200)
        self.assertEqual(status_response.json()["job"]["state"], "completed")
        final = self.runtime.orchestrator.get_task("retryable-task")
        self.assertEqual(final.state.value, "completed")
        self.assertEqual(final.task.attempt, 2)
        self.assertEqual(calls["count"], 2)

    def test_build_queues_planning_and_records_failure_in_job_history(self):
        def fail_planning(objective, criteria):
            raise ValueError("Planner response was not valid JSON.")

        self.runtime.plan_and_create_tasks = fail_planning
        response = self.client.post(
            "/v1/builds",
            headers={"Authorization": f"Bearer {self.human_token}"},
            json={"objective": "Build a small app."},
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["planning"], "queued")
        job_id = response.json()["job"]["job_id"]
        deadline = time.monotonic() + 5
        status_response = self.client.get(
            f"/v1/execution-jobs/{job_id}",
            headers={"Authorization": f"Bearer {self.human_token}"},
        )
        while status_response.status_code == 200 and status_response.json()["job"]["state"] in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(0.05)
            status_response = self.client.get(
                f"/v1/execution-jobs/{job_id}",
                headers={"Authorization": f"Bearer {self.human_token}"},
            )
        self.assertEqual(status_response.json()["job"]["state"], "failed")
        self.assertIn("Planner response was not valid JSON.", status_response.json()["job"]["error"])

    def test_build_without_model_provider_is_accepted_then_fails_actionably(self):
        response = self.client.post(
            "/v1/builds",
            headers={"Authorization": f"Bearer {self.human_token}"},
            json={"objective": "Build a small app."},
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["planning"], "queued")
        job_id = response.json()["job"]["job_id"]
        deadline = time.monotonic() + 5
        status_response = self.client.get(
            f"/v1/execution-jobs/{job_id}",
            headers={"Authorization": f"Bearer {self.human_token}"},
        )
        while status_response.status_code == 200 and status_response.json()["job"]["state"] in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(0.05)
            status_response = self.client.get(
                f"/v1/execution-jobs/{job_id}",
                headers={"Authorization": f"Bearer {self.human_token}"},
            )
        self.assertEqual(status_response.json()["job"]["state"], "failed")

    def test_human_can_submit_one_request_brain_build_job(self):
        class FakePlannerProvider:
            def complete(self, messages, **kwargs):
                return ProviderResponse(
                    "fake", "fake-model",
                    '{"steps":[{"step_id":"build","role":"builder",'
                    '"objective":"Build the requested module.",'
                    '"acceptance_criteria":["The module is created."],'
                    '"depends_on":[]}]}',
                )

        self.runtime.planner.providers = FakePlannerProvider()
        self.runtime.orchestrator.register_worker(
            worker_id="one-request-builder", role="builder",
            handler=lambda task: WorkerResult(
                WorkerResultStatus.COMPLETED, "Built the requested module.",
                changed_files=("module.py",),
            ),
        )
        response = self.client.post(
            "/v1/builds",
            headers={"Authorization": f"Bearer {self.human_token}"},
            json={"objective": "Build a simple module.", "acceptance_criteria": ["The module is created."]},
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["planning"], "queued")
        self.assertNotIn("task_ids", response.json())
        job_id = response.json()["job"]["job_id"]
        deadline = time.monotonic() + 5
        status_response = self.client.get(
            f"/v1/execution-jobs/{job_id}",
            headers={"Authorization": f"Bearer {self.human_token}"},
        )
        while status_response.status_code == 200 and status_response.json()["job"]["state"] in {"queued", "running"} and time.monotonic() < deadline:
            time.sleep(0.05)
            status_response = self.client.get(
                f"/v1/execution-jobs/{job_id}",
                headers={"Authorization": f"Bearer {self.human_token}"},
            )
        self.assertEqual(status_response.json()["job"]["state"], "completed")
        persisted_job = self.runtime.store.get_execution_job(job_id)
        self.assertGreaterEqual(len(persisted_job["task_ids"]), 1)
        self.assertEqual(len(persisted_job["task_ids"]), 1)
        direct_task = self.runtime.orchestrator.get_task(persisted_job["task_ids"][0]).task
        self.assertEqual(direct_task.objective, "Build a simple module.")
        self.assertEqual(direct_task.role, "builder")
        self.assertIn("BCS_EXECUTION_MODE=DIRECT", direct_task.request_context)


    def test_human_can_enqueue_server_profiled_integration_qa(self):
        profile_json = (
            '{"python-unit":[{"check_id":"unit","name":"Python unit tests",'
            '"argv":["python","-m","unittest","discover","-s","tests"]}]}'
        )
        env = {
            "BCS_QA_PROFILES_JSON": profile_json,
            "BCS_QA_ALLOWED_EXECUTABLES": "python,pytest",
            "BCS_QA_DOCKER_IMAGE": "bcs-qa:stable",
            "BCS_QA_ALLOWED_IMAGES": "bcs-qa:stable",
        }
        class FakeJobs:
            def __init__(self):
                self.submitted = None
            def start(self):
                pass
            def stop(self, timeout=5):
                return True
            def enqueue_workflow(self, job_type, task_ids, requested_by, *, metadata=None):
                self.submitted = (job_type, tuple(task_ids), requested_by, metadata)
                return {
                    "job_id": "job-qa-test", "state": "queued",
                    "job_type": job_type, "metadata": metadata,
                }
        jobs = FakeJobs()
        with patch.dict("os.environ", env, clear=False):
            app = create_app(
                runtime=self.runtime, authenticator=self.client.app.state.bcs_authenticator,
                git_manager=object(), execution_job_service=jobs,
            )
        integration = {
            "integration_id": "integration-a", "status": "awaiting_qa",
            "commit_sha": "a" * 40,
        }
        with patch.object(self.runtime, "integration_history", return_value=[integration]):
            with TestClient(app) as client:
                response = client.post(
                    "/v1/integrations/integration-a/qa",
                    headers={"Authorization": f"Bearer {self.human_token}"},
                    json={"profile_id": "python-unit"},
                )
                self.assertEqual(response.status_code, 202)
                self.assertEqual(response.json()["job"]["state"], "queued")
                self.assertEqual(response.json()["status_url"], "/v1/execution-jobs/job-qa-test")
        self.assertEqual(jobs.submitted[0], "integration_qa")
        self.assertEqual(jobs.submitted[1], ("integration-a",))
        self.assertEqual(jobs.submitted[3]["profile_ids"], ["python-unit"])
        self.assertEqual(jobs.submitted[3]["commit_sha"], "a" * 40)

    def test_human_can_enqueue_integration_qa_without_knowing_profile_ids(self):
        env = {
            "BCS_QA_PROFILES_JSON": (
                '{"python-unit-tests":[{"check_id":"unit","name":"Python unit tests",'
                '"argv":["python","-m","unittest","discover","-s","tests"]}]}'
            ),
            "BCS_QA_ALLOWED_EXECUTABLES": "python",
            "BCS_QA_DOCKER_IMAGE": "bcs-qa:stable",
            "BCS_QA_ALLOWED_IMAGES": "bcs-qa:stable",
        }
        class FakeJobs:
            def __init__(self):
                self.submitted = None
            def start(self):
                pass
            def stop(self, timeout=5):
                return True
            def enqueue_workflow(self, job_type, task_ids, requested_by, *, metadata=None):
                self.submitted = (job_type, tuple(task_ids), requested_by, metadata)
                return {"job_id": "job-auto-qa", "state": "queued", "job_type": job_type, "metadata": metadata}
        jobs = FakeJobs()
        with patch.dict("os.environ", env, clear=False):
            app = create_app(
                runtime=self.runtime, authenticator=self.client.app.state.bcs_authenticator,
                git_manager=object(), execution_job_service=jobs,
            )
        integration = {
            "integration_id": "integration-auto", "status": "awaiting_qa",
            "commit_sha": "d" * 40, "included_groups": ["group-auto"],
        }
        task_record = SimpleNamespace(
            task=SimpleNamespace(workspace_group_id="group-auto"),
            result=SimpleNamespace(changed_files=("src/main.py",)),
        )
        with patch.object(self.runtime, "integration_history", return_value=[integration]):
            with patch.object(
                self.runtime.orchestrator, "snapshot",
                return_value=SimpleNamespace(tasks=(task_record,)),
            ):
                with TestClient(app) as client:
                    response = client.post(
                        "/v1/integrations/integration-auto/qa",
                        headers={"Authorization": f"Bearer {self.human_token}"},
                        json={},
                    )
                    self.assertEqual(response.status_code, 202)
        self.assertEqual(jobs.submitted[3]["profile_ids"], ["python-unit-tests"])

    def test_worker_cannot_start_integration_qa_even_with_scope(self):
        with patch.dict("os.environ", {
            "BCS_QA_PROFILES_JSON": '{"tests":[{"check_id":"unit","name":"Unit","argv":["pytest"]}]}',
            "BCS_QA_ALLOWED_EXECUTABLES": "pytest",
            "BCS_QA_DOCKER_IMAGE": "bcs-qa:stable",
            "BCS_QA_ALLOWED_IMAGES": "bcs-qa:stable",
        }, clear=False):
            app = create_app(
                runtime=self.runtime, authenticator=self.client.app.state.bcs_authenticator,
                git_manager=object(),
            )
        client = TestClient(app)
        response = client.post(
            "/v1/integrations/integration-a/qa",
            headers={"Authorization": f"Bearer {self.worker_token}"},
            json={"profile_id": "tests"},
        )
        self.assertEqual(response.status_code, 403)
        client.close()

    def test_qa_profile_rejects_unapproved_executable(self):
        with patch.dict("os.environ", {
            "BCS_QA_PROFILES_JSON": '{"unsafe":[{"check_id":"one","name":"Unsafe","argv":["sh","-c","id"]}]}',
            "BCS_QA_ALLOWED_EXECUTABLES": "python,pytest",
        }, clear=False):
            with self.assertRaises(RuntimeError):
                _qa_profiles_from_environment()

    def test_git_manager_bootstraps_separate_persistent_project_repository(self):
        with tempfile.TemporaryDirectory() as folder:
            volume = Path(folder)
            with patch.dict(
                "os.environ",
                {
                    "RAILWAY_VOLUME_MOUNT_PATH": str(volume),
                    "PATH": os.environ.get("PATH", ""),
                },
                clear=True,
            ):
                manager = _git_manager_from_environment()
                self.assertEqual(manager.repository_root, volume / "projects" / "repository")
                self.assertEqual(manager.worktree_root, volume / "projects" / "worktrees")
                self.assertEqual(
                    manager._run(["symbolic-ref", "--short", "HEAD"]).stdout.strip(),
                    "development",
                )
                first = manager.workspace_for_group("test-project")
                self.assertTrue(first.root.is_dir())
                self.assertNotEqual(first.root, manager.repository_root)
                self.assertTrue((first.root / "README.md").is_file())
                self.assertEqual(
                    _git_manager_from_environment().repository_root,
                    manager.repository_root,
                )
        with tempfile.TemporaryDirectory() as folder:
            repository = Path(folder) / "separate-project-repository"
            worktrees = Path(folder) / "isolated-worktrees"
            with patch.dict(
                "os.environ",
                {
                    "BCS_GIT_REPOSITORY_ROOT": str(repository),
                    "BCS_GIT_WORKTREE_ROOT": str(worktrees),
                    "PATH": os.environ.get("PATH", ""),
                },
                clear=True,
            ):
                manager = _git_manager_from_environment()
                self.assertTrue((repository / ".git").is_dir())
                self.assertTrue(worktrees.is_dir())
                self.assertEqual(
                    manager._run(["symbolic-ref", "--short", "HEAD"]).stdout.strip(),
                    "development",
                )

    def test_git_manager_requires_both_operator_configured_paths(self):
        with patch.dict(
            "os.environ",
            {"BCS_GIT_REPOSITORY_ROOT": "/tmp/repo"},
            clear=True,
        ):
            with self.assertRaises(RuntimeError):
                _git_manager_from_environment()

    def test_decision_body_rejects_unrecognized_fields(self):
        response = self.client.post(
            "/v1/approvals/unknown/decision",
            headers={"Authorization": f"Bearer {self.human_token}"},
            json={"approved": True, "actor_type": "human"},
        )
        self.assertEqual(response.status_code, 422)


    def test_remote_qa_agent_claims_only_queued_integration_qa_and_renews_lease(self):
        agent_token = "remote-qa-agent-test-secret"
        agent = Principal("qa-agent-test", ActorType.WORKER, frozenset({"qa:agent", "tasks:read"}))
        auth = TokenAuthenticator({hashlib.sha256(agent_token.encode()).hexdigest(): agent})
        env = {
            "BCS_QA_REMOTE_AGENT_ENABLED": "true",
            "BCS_QA_PROFILES_JSON": (
                '{"python-unit":[{"check_id":"unit","name":"Unit tests","argv":["python","-m","pytest"]}],'
                '"python-style":[{"check_id":"style","name":"Style check","argv":["python","-m","compileall"]}]}'
            ),
            "BCS_QA_ALLOWED_EXECUTABLES": "python",
            "BCS_QA_DOCKER_IMAGE": "bcs-qa-python:3.14",
            "BCS_QA_ALLOWED_IMAGES": "bcs-qa-python:3.14",
        }
        with patch.dict(os.environ, env, clear=False):
            app = create_app(runtime=self.runtime, authenticator=auth)
        now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
        self.runtime.store.enqueue_execution_job(
            job_id="remote-qa-api-job", task_ids=("integration-api",), requested_by="owner",
            now=now, job_type="integration_qa",
            metadata={"integration_id": "integration-api", "profile_ids": ["python-unit", "python-style"], "commit_sha": "b" * 40},
        )
        integration = {"integration_id": "integration-api", "status": "awaiting_qa", "commit_sha": "b" * 40}
        with patch.object(self.runtime, "integration_history", return_value=[integration]):
            with TestClient(app) as client:
                headers = {"Authorization": f"Bearer {agent_token}"}
                response = client.get("/v1/qa-agent/jobs/next", headers=headers)
                self.assertEqual(response.status_code, 200)
                job = response.json()["job"]
                self.assertEqual(job["job_id"], "remote-qa-api-job")
                self.assertEqual(job["checks"][0]["argv"], ["python", "-m", "pytest"])
                self.assertEqual(job["checks"][1]["check_id"], "style")
                heartbeat = client.post(
                    "/v1/qa-agent/jobs/remote-qa-api-job/heartbeat",
                    headers=headers, json={"attempt": job["attempt"]},
                )
                self.assertEqual(heartbeat.status_code, 200)
                self.assertTrue(heartbeat.json()["renewed"])
                self.assertEqual(client.get("/health").json()["executable_qa"], "remote_runner_ready")

    def test_remote_qa_agent_result_is_rebuilt_from_trusted_profile_and_persisted(self):
        agent_token = "remote-qa-result-test-secret"
        agent = Principal("qa-agent-result", ActorType.WORKER, frozenset({"qa:agent", "tasks:read"}))
        auth = TokenAuthenticator({hashlib.sha256(agent_token.encode()).hexdigest(): agent})
        env = {
            "BCS_QA_REMOTE_AGENT_ENABLED": "true",
            "BCS_QA_PROFILES_JSON": (
                '{"python-unit":[{"check_id":"unit","name":"Unit tests","argv":["python","-m","pytest"]}],'
                '"python-style":[{"check_id":"style","name":"Style check","argv":["python","-m","compileall"]}]}'
            ),
            "BCS_QA_ALLOWED_EXECUTABLES": "python",
            "BCS_QA_DOCKER_IMAGE": "bcs-qa-python:3.14",
            "BCS_QA_ALLOWED_IMAGES": "bcs-qa-python:3.14",
        }
        with patch.dict(os.environ, env, clear=False):
            app = create_app(runtime=self.runtime, authenticator=auth)
        now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
        self.runtime.store.enqueue_execution_job(
            job_id="remote-qa-result-job", task_ids=("integration-result",), requested_by="owner",
            now=now, job_type="integration_qa",
            metadata={"integration_id": "integration-result", "profile_ids": ["python-unit", "python-style"], "commit_sha": "c" * 40},
        )
        integration = {"integration_id": "integration-result", "status": "awaiting_qa",
                       "commit_sha": "c" * 40, "included_groups": ["group-a"]}
        task = SimpleNamespace(task=SimpleNamespace(workspace_group_id="group-a", task_id="task-a"))
        snapshot = SimpleNamespace(tasks=[task])
        with patch.object(self.runtime, "integration_history", return_value=[integration]), \
             patch.object(self.runtime.orchestrator, "snapshot", return_value=snapshot), \
             patch.object(self.runtime, "_attach_qa_report_to_integration") as attach:
            with TestClient(app) as client:
                headers = {"Authorization": f"Bearer {agent_token}"}
                claimed = client.get("/v1/qa-agent/jobs/next", headers=headers).json()["job"]
                started = now.isoformat()
                finished = (__import__("datetime").datetime.now(__import__("datetime").timezone.utc)).isoformat()
                response = client.post(
                    "/v1/qa-agent/jobs/remote-qa-result-job/result", headers=headers,
                    json={"attempt": claimed["attempt"], "commit_sha": "c" * 40,
                          "started_at": started, "finished_at": finished,
                          "checks": [
                              {"check_id": "unit", "exit_code": 0,
                               "stdout": "1 passed", "stderr": "", "timed_out": False,
                               "blocked": False, "reason": ""},
                              {"check_id": "style", "exit_code": 0,
                               "stdout": "compiled", "stderr": "", "timed_out": False,
                               "blocked": False, "reason": ""},
                          ]},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["qa_status"], "passed")
        attach.assert_called_once()
        self.assertEqual(self.runtime.store.get_execution_job("remote-qa-result-job")["state"], "completed")

    def test_remote_qa_agent_endpoint_requires_dedicated_scope(self):
        token = "worker-without-agent-scope"
        principal = Principal("ordinary-worker", ActorType.WORKER, frozenset({"tasks:read"}))
        auth = TokenAuthenticator({hashlib.sha256(token.encode()).hexdigest(): principal})
        env = {
            "BCS_QA_REMOTE_AGENT_ENABLED": "true",
            "BCS_QA_PROFILES_JSON": '{"python-unit":[{"check_id":"unit","name":"Unit","argv":["python"]}]}',
            "BCS_QA_ALLOWED_EXECUTABLES": "python",
            "BCS_QA_DOCKER_IMAGE": "bcs-qa-python:3.14",
            "BCS_QA_ALLOWED_IMAGES": "bcs-qa-python:3.14",
        }
        with patch.dict(os.environ, env, clear=False):
            app = create_app(runtime=self.runtime, authenticator=auth)
        with TestClient(app) as client:
            response = client.get("/v1/qa-agent/jobs/next", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(response.status_code, 403)


if __name__ == "__main__":
    unittest.main()