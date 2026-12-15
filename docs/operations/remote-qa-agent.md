# Remote executable QA agent

BCS can keep its API/control plane on Railway while executing integration QA on either a trusted Windows host with Docker Desktop or an ephemeral GitHub-hosted Actions runner. The agent is **pull-only**: it makes outbound HTTPS requests to BCS, exposes no listener, and does not publish the Docker daemon.

## Security model

- Railway queues `integration_qa` execution jobs and excludes them from its ordinary background worker when `BCS_QA_REMOTE_AGENT_ENABLED=true`.
- A dedicated worker principal needs only `qa:agent` and `tasks:read`. Keep the human token set intact; add the worker digest through `BCS_API_TOKEN_HASHES_EXTRA`.
- The agent downloads the exact integrated commit archive over authenticated HTTPS, rejects path traversal and symlinks, and extracts it into a temporary directory.
- Each check runs in the operator-selected, locally allowlisted image with network disabled, a read-only root filesystem, read-only workspace mount, dropped Linux capabilities, no-new-privileges, PID/memory/CPU limits, and a bounded timeout/output size.
- Build execution automatically enqueues the exact integrated commit and all matching trusted QA profiles for remote execution; the ordinary Railway worker deliberately leaves integration_qa jobs queued.
- The API rebuilds the QA report from the trusted server-side profile and observed process results. It does not accept a worker-supplied command or QA status.
- For generated DOCX files, the API invokes only its fixed standard-library packaging script against the controller-owned worktree before integration; the remote agent then performs read-only DOCX integrity QA. The packager bounds input size, package entry count and expanded ZIP size.
- Do not expose the Docker socket or enable a public TCP Docker endpoint.

## Railway environment

Configure these only after creating a dedicated worker token and storing its SHA-256 digest (never the plaintext token) in `BCS_API_TOKEN_HASHES_EXTRA`:

- `BCS_QA_REMOTE_AGENT_ENABLED=true`
- `BCS_QA_DOCKER_IMAGE=bcs-qa-python:3.14`
- `BCS_QA_ALLOWED_IMAGES=bcs-qa-python:3.14`
- `BCS_QA_ALLOWED_EXECUTABLES=python`
- BCS_QA_PROFILES_JSON (configure both trusted profiles):

```json
{
  "python-unit-tests": [
    {
      "check_id": "pytest",
      "name": "Python unit tests",
      "argv": ["python", "-B", "-m", "pytest", "-p", "no:cacheprovider", "-q"]
    }
  ],
  "docx-integrity": [
    {
      "check_id": "docx-integrity",
      "name": "DOCX integrity",
      "argv": ["python", "/opt/bcs/qa_scripts/docx_integrity.py", "/workspace"]
    }
  ]
}
```


For the Windows-host option, the selected Docker image must exist on that host. The GitHub-hosted workflow builds the same pinned image on each ephemeral runner; Railway does not need a Docker daemon.

## GitHub-hosted runner (no always-on PC required)

The repository includes `.github/workflows/remote-qa-agent.yml`. It runs on GitHub-hosted Ubuntu runners every five minutes and can also be started manually from the Actions tab. Each run builds the pinned QA image from `Dockerfile.qa`, polls BCS once, and exits. This avoids keeping a Windows PC online; a queued QA job may wait until the next scheduled run.

To enable it:

1. Create a dedicated worker bearer token locally. Do not paste it into chat or commit it.
2. Add its SHA-256 digest to Railway's `BCS_API_TOKEN_HASHES_EXTRA` as a worker principal with only `qa:agent` and `tasks:read` scopes. Keep the existing human token configuration intact.
3. Set the Railway QA variables and trusted profiles listed above, including `BCS_QA_REMOTE_AGENT_ENABLED=true`.
4. In the GitHub repository, add an Actions repository secret named `BCS_REMOTE_QA_AGENT_TOKEN` containing the same plaintext worker token. GitHub Actions injects it only into the runner process; the workflow writes it to a temporary file with owner-only permissions and removes the file when the step exits.
5. Run **BCS remote executable QA** manually once from GitHub Actions. A successful workflow run proves the agent connected and polled; it proves a test passed only when the BCS integration QA record contains executed, passing checks.

If the repository secret is absent, the workflow safely exits without attempting authentication. The workflow targets the Railway development API only. It does not deploy BCS or promote generated projects.

## Agent environment

Set these variables in the agent process or its scheduled-task launcher:

- `BCS_REMOTE_QA_API_BASE_URL=https://bcs-api-development.up.railway.app`
- `BCS_REMOTE_QA_AGENT_TOKEN_FILE` to a local file containing only the dedicated bearer token
- `BCS_REMOTE_QA_DOCKER_IMAGE=bcs-qa-python:3.14`
- `BCS_REMOTE_QA_ALLOWED_EXECUTABLES=python`
- Optional: `BCS_REMOTE_QA_CHECK_TIMEOUT_SECONDS=300`, `BCS_REMOTE_QA_POLL_SECONDS=10`

Build the image locally from the repository root with `docker build -f Dockerfile.qa -t bcs-qa-python:3.14 .`.

Run once for a connectivity check with:

```powershell
python scripts/bcs_remote_qa_agent.py --once
```

Run continuously with:

```powershell
python scripts/bcs_remote_qa_agent.py
```

The agent verifies Docker availability before polling. `/health` reports `remote_runner_waiting_for_agent` until the agent polls, and `remote_runner_ready` while a verified agent has checked in within the last 120 seconds. A successful poll proves connectivity, not that a QA job has passed; job results are recorded separately.

## Release boundary

The remote bridge must be enabled only after the worker credential is installed and its digest is configured. Railway development is the first rollout target. Keep production separate until a production environment, provider credentials, release checks and production-specific data/backup policies have been verified.
