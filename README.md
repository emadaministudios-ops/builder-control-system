# Builder Control System (BCS)

BCS is a local-first, AI-assisted build controller. It turns a user objective into a dependency-aware plan, assigns specialist agents to isolated Git worktrees, reviews proposed changes, integrates completed work, runs controller-owned Docker QA, and records downloadable results.

## Core workflow

1. **Intake and planning** — validate the request and create a dependency graph.
2. **Specialist execution** — run the requirements, architecture, backend, frontend, testing, documentation, integration and QA roles as appropriate.
3. **Isolation** — each implementation group receives a controller-managed Git worktree. Agents can read and edit files in their worktree; they cannot execute arbitrary shell commands or choose repository paths.
4. **Review and repair** — controller-owned source review records findings and can create bounded repair work.
5. **Integration** — only completed workspaces that actually changed files are integrated into the configured development branch.
6. **Executable QA** — trusted, allowlisted Docker profiles run against the exact integrated commit. Evidence and results are persisted.
7. **Delivery** — the dashboard exposes task/job outcomes, integration history and downloadable artifacts.

## Get the source onto a new machine

BCS source code and project history are maintained in this GitHub repository. Clone it to any working folder; the old `E:\\Documents\\BCS-Launcher` path is specific to a previous Windows setup and is not required.

```powershell
git clone https://github.com/emadaministudios-ops/builder-control-system.git
cd builder-control-system
python -m pip install -r requirements.txt
```

For a basic local API session, follow [API setup](docs/operations/api-setup.md). The dashboard is served by the API at `http://127.0.0.1:8000/dashboard/` and the health endpoint is `http://127.0.0.1:8000/health`.

A working API process is not, by itself, a complete build runner. Autonomous builds also require an operator-configured model provider, trusted Git repository/worktree storage, and controller-owned executable QA profiles. See the [API setup](docs/operations/api-setup.md) and [component assessment](docs/architecture/component-assessment.md) for the current boundaries. Never commit bearer tokens, provider keys, local databases, or machine-specific configuration.

## Model configuration

BCS supports multiple OpenAI-compatible providers and ordered fallback.

The current launcher configuration uses:

- **Groq** as the preferred cloud provider.
- **Ollama / qwen3.5:4b** as the local specialist-worker fallback.
- **Ollama / qwen3.5:0.8b** as the lightweight planner. It is unloaded immediately after planning when it differs from the worker model, preventing both models from staying resident together on the 8 GB development machine.

Relevant environment settings:

| Variable | Purpose |
|---|---|
| `BCS_DEFAULT_PROVIDER` | Preferred provider for specialist workers |
| `BCS_BACKUP_PROVIDERS` | Additional cloud provider definitions |
| `BCS_OLLAMA_MODEL` | Local specialist-worker model |
| `BCS_OLLAMA_BASE_URL` | Local Ollama endpoint |
| `BCS_OLLAMA_PLANNER_MODEL` | Model used by BRAIN planning; a different planner model is unloaded after each call |
| `BCS_PLANNER_PROVIDER_ID` | Provider ID used by BRAIN planning |
| `BCS_PLANNER_MAX_TOKENS` | Planning response limit |
| `BCS_WORKER_MAX_TOKENS` | Specialist response limit |
| `BCS_MAX_CONCURRENCY` | Maximum concurrent specialist calls (the launcher sets 1 for low-memory stability) |

The Windows launcher stores the Groq key in a user-scoped DPAPI-protected file. Supply or rotate provider keys through the launcher key setup flow; never commit plaintext keys, bearer tokens, or local configuration files.

## Docker QA

The operator controls QA profiles through `BCS_QA_PROFILES_JSON`, the exact Docker image through `BCS_QA_DOCKER_IMAGE`, and the image allowlist through `BCS_QA_ALLOWED_IMAGES`. Clients cannot submit arbitrary commands, image names, repository paths or Docker arguments.

The current Windows launcher uses the prebuilt `bcs-qa-python:3.14` image. The QA container is run with network disabled, a read-only source mount and bounded temporary storage. QA is only marked passed when a configured command actually executes and every check passes.

## Development and tests

Install dependencies:

```powershell
python -m pip install -r requirements.txt
```

Run the full test suite:

```powershell
python -m unittest discover -s tests -p "test_*.py"
```

Check the dashboard JavaScript:

```powershell
node --check dashboard/app.js
```

Validate Docker Compose configuration:

```powershell
docker compose config --quiet
```

Do not report a build or test as successful unless it was executed and its result was observed.

## Security and operational boundaries

- Keep bearer tokens, API keys, DPAPI files, SQLite databases, logs, worktrees and runtime data out of Git.
- The dashboard keeps the bearer token in page memory; do not share it or paste it into chat.
- Model-generated text is untrusted. File edits pass through the workspace gateway and path validation.
- Agents cannot approve releases, select arbitrary Docker commands, push to GitHub or deploy services.
- Integration promotion is human-gated. The local Git manager targets the `development` branch; `main` is not a promotion target.
- The local SQLite queue is a single-instance development persistence adapter. A production multi-replica deployment still requires shared database/queue infrastructure, TLS, token rotation, backups, rate limiting and monitoring.
- The Railway `development` service is a separate deployment. It must be explicitly released after code has been reviewed and verified; local changes do not automatically update it.

## Project documentation

- [API setup](docs/operations/api-setup.md)
- [System overview](docs/architecture/system-overview.md)
- [Worker execution](docs/architecture/worker-execution.md)
- [Component assessment](docs/architecture/component-assessment.md)
- [Worker contracts](docs/contracts/worker-contracts.md)