# BCS Current Component Assessment

**Last reviewed:** 2026-12-06
**Active development branch:** `development`
**Scope:** Current repository source and the connected Windows/Railway development environments.

This replaces the original design-only assessment. The source modules and tests described below are present in the repository; conclusions are based on current code inspection and observed runtime/test results.

## Current implementation

| Component | Current implementation | Assessment |
|---|---|---|
| BRAIN planning | Strict, schema-validated dependency plans; configurable provider/model; persisted task context; rejects copied schema-placeholder objectives and criteria | Implemented; live local planner smoke tests produced dependency plans |
| Orchestration | Durable SQLite-backed task records, dependency-aware waves, bounded retries and worker dispatch | Implemented for a single local API instance |
| Specialist team | Nine registered specialist roles using structured work proposals | End-to-end delivery verified with the architect role; builder response handling now ignores unused top-level metadata while retaining strict required fields and file-edit validation; live builder reliability still needs another end-to-end proof |
| Approval and policy | Deterministic actor scopes, human approval decisions, path/capability validation | Implemented; models cannot grant themselves permissions |
| Workspace isolation | Controller-owned Git worktrees, workspace-group reuse, protected integration branches | Implemented locally; not configured on the current Railway service |
| Source review and repair | Controller-owned review cycles, one bounded schema-correction retry per pass, and bounded repair tasks | Two independent source-review cycles passed on the integrated calculator build; source review remains separate from executable tests |
| Executable QA | Allowlisted controller-owned Docker profiles, network-disabled container, read-only source mount, captured evidence | End-to-end integrated build passed controller-owned Docker QA against the exact integration commit |
| Evidence and history | Persisted QA assessments, execution evidence, integration history and job outcomes | Implemented in the local SQLite adapter |
| Execution-job recovery | Expiring job leases, heartbeat ownership, persisted planned task IDs, inspected workspace recovery | Planned IDs survive restart; interrupted tasks auto-retry only when the workspace is missing or clean and has no commits ahead of the base branch. Dirty, orphaned, committed, or uncertain workspaces are preserved for inspection |
| Dashboard | Task/job status, approvals, integration history, downloadable artifacts and previous-task library | Implemented; JavaScript syntax check passes |
| Provider routing | Preferred cloud provider, ordered fallback, local Ollama provider, separate planner provider | Implemented; local failover verified; Groq currently responds HTTP 403 |
| Cloud service | Railway development API is deployed and its public health endpoint returns HTTP 200 | Control API is online, but not a complete remote build runner |

## Verified results

- Current clean full repository test run: **319 tests passed, 1 skipped** (latest clean host run).
- Focused provider/runtime regression suite: **42 tests passed**.
- Python source compilation, dashboard JavaScript syntax, and `git diff --check` passed.
- Docker QA executed the updated repository test suite in an isolated container with network disabled and a read-only source mount: **319 tests passed**.
- Local Ollama provider returned a valid response; the provider registry correctly fell back from Groq to Ollama.
- The lightweight Qwen 3.5 0.8B model produced a valid dependency plan. The launcher uses Qwen 3.5 0.8B for planning and Qwen 3.5 4B for specialist work; specialist concurrency is limited to one on the 8 GB development machine. The validation run used 0.8B for the remaining QA review to avoid 4B latency.
- Local BCS end-to-end calculator build completed through source review, isolated Git integration and Docker QA. Integration commit: `af10c44aef8c17f61b84fcef241f0e97c6d104fd`; Docker QA run: `qa_f659c1f491a248ddba85398c9691ea7f`; executed Python unit-test profile exited `0`.
- Delivered a verified copy to `E:\\Documents\\BCS-Generated-Projects\\Calculator-Project` and a ZIP at `E:\\Documents\\BCS-Generated-Projects\\Calculator-Project.zip`; copied project tests and ZIP integrity both passed.
- Railway `bcs-api` deployment is online with one running replica and no active Railway notifications.

## Known gaps and release blockers

1. **Groq access:** the configured Groq key receives HTTP 403 for both configured production models. Local Ollama fallback works, but cloud inference is not currently verified.
2. **Local resource limits:** the development PC has approximately 8 GB RAM and can be memory-constrained when another local model application is using Qwen 3.5 4B. The launcher therefore sets specialist concurrency to one. Do not stop unrelated user processes or change Windows paging settings automatically.
3. **Railway build execution:** the Railway service is healthy as an API, but its current configuration does not include the trusted Git repository/worktree paths or controller-owned Docker QA configuration. Its health response reports executable QA as not configured. It is not yet a remote autonomous build-and-delivery host.
4. **Production persistence:** the current cloud service is a single-replica development deployment using the SQLite-oriented architecture. Production multi-replica operation requires shared transactional persistence/queueing, recovery semantics, backups, TLS, token rotation, rate limiting and monitoring.
5. **Release automation:** integration promotion is deliberately human-gated. BCS does not push to GitHub or deploy to Railway automatically.

## Security and integration decisions

- Keep model-generated text untrusted. Workers submit structured proposals through the workspace gateway; they do not receive arbitrary shell access.
- Keep repository roots, worktree paths, Docker images, commands and resource limits operator-controlled.
- Require executed checks and retained evidence before reporting executable QA as passed.
- Keep local databases, worktrees, bearer tokens, encrypted key files and runtime logs out of Git.
- Keep `main` protected. Local integration targets `development`; cloud releases require an explicit deployment decision.
- Do not import legacy Approval Agent shell execution or model-generated risk scores as an authorization boundary.

## Next completion sequence

1. **Completed 2026-12-06:** confirmed the launcher loads the configured providers and single-concurrency setting, restarted the local API, and verified health `ok` plus dashboard HTTP 200. The API health field still reports `configuration_present_runner_unverified` because runner verification is not persisted across runtime processes; the isolated build itself has a recorded Docker QA pass.
2. **Implemented 2026-12-06:** on restart, inspect the controller-owned Git worktree before retrying an interrupted specialist task. Requeue only when the workspace is absent or clean with no commits ahead of `development`; increment the bounded task attempt. Preserve dirty, committed, orphaned, unknown, or exhausted work for manual inspection. No workspace is reset or discarded.
3. Improve builder-specialist structured-response reliability; the architect produced all deliverables, but a separate builder subtask failed schema validation and was excluded from the successful integration.
4. Keep running the clean host and Docker test suites after changes; latest result is 319 passed, 1 skipped on host and 319 passed in Docker.
5. Resolve the Groq 403 through a valid provider credential or provider-side account access; keep Ollama as the fallback.
6. Decide whether the Railway development service should become a full remote runner. That requires persistent Git/worktree storage and an approved executable QA runner, followed by an explicitly authorized deployment.
7. Only after the above checks pass, prepare a release commit and verify the target branch; do not deploy without explicit release authorization.