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

## Windows quick start

The supported development launcher for the current Windows setup is:

```powershell
& "E:\Documents\BCS-Launcher\start.ps1"
```

Then open:

- Dashboard: http://127.0.0.1:8000/dashboard/
- Health: http://127.0.0.1:8000/health

The launcher loads machine-local configuration, prepares the trusted Git workspace, optionally starts Ollama, unlocks provider credentials and starts the API. Do not copy local tokens, API keys, encrypted vault files or DPAPI caches into this repository.

## Model configuration and routing

BCS supports multiple OpenAI-compatible cloud providers and local Ollama models. Unpinned requests are routed adaptively:

- BCS filters providers by task capability (general chat, coding or planning), samples suitable configured providers, measures successful response latency and prefers the fastest measured healthy provider.
- The lightweight `ollama-planner` model is planning-only; it cannot be selected for general chat or coding work.
- Failed providers enter a cooldown based on the failure type, avoiding repeated waits on invalid credentials, billing errors, rate limits, missing models or unreachable endpoints.
- Online providers are tried before local Ollama fallbacks during initial discovery.
- Set `BCS_PLANNER_PROVIDER_ID` only when deliberately pinning the planner. The supported local launcher leaves it unset so planning can use adaptive routing.
- `BCS_DEFAULT_PROVIDER` is only the initial sampling preference; it is not a permanent provider lock.
- The visible assistant identity remains **BCS**. Provider IDs and sanitized failure reasons are available through the authenticated `GET /v1/providers/health` diagnostics endpoint.

The current local launcher has OpenAI and Groq cloud definitions, plus Ollama `qwen3.5:4b` and `qwen3.5:0.8b` local definitions. Only providers with valid configured credentials and model IDs are usable.

| Variable | Purpose |
|---|---|
| `BCS_DEFAULT_PROVIDER` | Initial provider sampling preference |
| `BCS_BACKUP_PROVIDERS` | Additional cloud provider definitions; secrets stay in environment variables |
| `BCS_CLOUD_TIMEOUT_SECONDS` | Bounded request timeout for the cloud provider |
| `BCS_OLLAMA_MODEL` | Local specialist-worker model |
| `BCS_OLLAMA_BASE_URL` | Local Ollama endpoint |
| `BCS_OLLAMA_PLANNER_MODEL` | Lightweight local planner model |
| `BCS_PLANNER_PROVIDER_ID` | Optional explicit planner pin; leave unset for adaptive routing |
| `BCS_PLANNER_MAX_TOKENS` | Planning response limit |
| `BCS_WORKER_MAX_TOKENS` | Specialist response limit |
| `BCS_MAX_CONCURRENCY` | Maximum concurrent specialist calls (the launcher sets 1 for low-memory stability) |

### Portable credential storage

The Windows launcher supports an encrypted, portable provider-key vault. Initialize it with `Initialize-BCSCredentialVault.ps1`, export only the encrypted `credentials.vault` file for backup, and restore it on another PC with `Import-BCSCredentialVault.ps1`. The vault uses a user-held passphrase; Windows DPAPI caches that passphrase locally for convenience. Never copy the DPAPI cache to another PC. See [Portable Credential Vault](docs/credential-vault.md) for the full procedure.

When no portable vault has been initialized, the launcher continues to use the existing environment-variable and DPAPI credential sources.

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
- [Portable Credential Vault](docs/credential-vault.md)
- [System overview](docs/architecture/system-overview.md)
- [Worker execution](docs/architecture/worker-execution.md)
- [Component assessment](docs/architecture/component-assessment.md)
- [Worker contracts](docs/contracts/worker-contracts.md)