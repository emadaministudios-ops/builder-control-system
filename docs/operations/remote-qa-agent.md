# Remote executable QA agent

BCS runs its API and cloud build worker on Render while executing integration QA on a trusted Windows host with Docker Desktop. The agent is **pull-only**: it makes outbound HTTPS requests to BCS, exposes no listener, and does not publish the Docker daemon.

## Security model

- Render queues `integration_qa` execution jobs and excludes them from its in-process cloud build worker when `BCS_QA_REMOTE_AGENT_ENABLED=true`.
- A dedicated worker principal needs only `qa:agent` and `tasks:read`. Keep the human token set intact; add the worker digest through `BCS_API_TOKEN_HASHES_EXTRA` using `actor_type: "worker"`.
- The agent downloads the exact integrated commit archive over authenticated HTTPS, rejects path traversal and symlinks, runs checks in a temporary directory, and saves the ZIP plus extracted project to the PC artifact directory.
- Each check runs in the operator-selected, locally allowlisted image with network disabled, a read-only root filesystem, read-only workspace mount, dropped Linux capabilities, no-new-privileges, PID/memory/CPU limits, and a bounded timeout/output size.
- Build execution automatically enqueues the exact integrated commit and matching trusted QA profiles for remote execution; the Render in-process worker deliberately leaves `integration_qa` jobs queued.
- The API rebuilds the QA report from the trusted server-side profile and observed process results. It does not accept a worker-supplied command or QA status.
- For generated DOCX files, the API invokes only its fixed standard-library packaging script against the controller-owned worktree before integration; the remote agent then performs read-only DOCX integrity QA. The packager bounds input size, package entry count and expanded ZIP size.
- Do not expose the Docker socket or enable a public TCP Docker endpoint.

## Render environment

Configure these only after creating a dedicated worker token and storing its SHA-256 digest (never the plaintext token) in `BCS_API_TOKEN_HASHES_EXTRA`:

The worker token entry has this shape (replace the digest locally; do not commit the token or digest):

```json
[{"token_sha256":"64-character-lowercase-sha256","actor_id":"pc-qa-agent","actor_type":"worker","scopes":["qa:agent","tasks:read"]}]
```

The human dashboard token belongs in `BCS_API_TOKEN_HASHES`, not the worker list.

- `BCS_GIT_REPOSITORY_ROOT=/tmp/bcs-projects/repository`
- `BCS_GIT_WORKTREE_ROOT=/tmp/bcs-projects/worktrees`
- `BCS_TASK_WORKER_MODE=autonomous`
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


The selected Docker image must exist on the local agent host. The same image name is allowlisted by the API and configured locally; Render does not need a Docker daemon.

## Agent environment

Set these variables in the agent process or its scheduled-task launcher:

- `BCS_REMOTE_QA_API_BASE_URL=https://bcs-api-preview.onrender.com`
- `BCS_REMOTE_QA_AGENT_TOKEN_FILE` to a local file containing only the dedicated bearer token
- `BCS_REMOTE_QA_DOCKER_IMAGE=bcs-qa-python:3.14`
- `BCS_REMOTE_QA_ALLOWED_EXECUTABLES=python`
- `BCS_REMOTE_QA_ARTIFACT_ROOT=E:/Documents/BCS-Generated-Projects/remote-artifacts`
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

The agent verifies Docker availability before polling. Each successful QA download is retained under `E:/Documents/BCS-Generated-Projects/remote-artifacts/<integration>/<commit>/` as `project.zip`, an extracted `workspace`, and QA result metadata. `/health` reports `remote_runner_waiting_for_agent` until the agent polls, and `remote_runner_ready` while a verified agent has checked in within the last 120 seconds. A successful poll proves connectivity, not that a QA job has passed; job results are recorded separately.

The Render cloud build worker runs inside the existing web service, so no separate paid Render Background Worker is created. On Render Free, the service filesystem is ephemeral and the service sleeps after 15 minutes without inbound traffic. The PC agent's 10-second polling keeps the API awake while the agent is online; it also preserves every received project archive on the PC. Keep the PC agent online while builds are running. If the PC is offline, remote QA stays queued and a Render restart can discard the temporary cloud worktree.

## Release boundary

The remote bridge must be enabled only after the worker credential is installed and its digest is configured. Render preview is the first rollout target. Keep production separate until a production environment, provider credentials, release checks and production-specific data/backup policies have been verified.
