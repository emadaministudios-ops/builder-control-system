KEEP BRAIN CONTEXT — ARCHIVE
Date: 2026-12-01
Repository: emadaministudios-ops/builder-control-system
Branch: keep-brain-context/archive-2026-12-01

This archive preserves the two separately maintained Python components recovered from the user's saved project files:
- brain.py — BRAIN multi-agent core (planner, parallel specialists, critic, synthesizer, API, and brain_state.json runtime persistence).
- approval_agent.py — independent approval-gate agent with auto, manual, and reviewed modes.

The two components are intentionally kept separate. Their source contents were copied without implementation changes.

Important exclusions:
- brain_state.json is runtime/user memory data and was not present among the recovered source files; it is not fabricated here.
- API keys, tokens, passwords, and encrypted credential files must never be committed.
- BCS Launcher config.ps1 and other machine-specific files were not located in the recovered Library artifacts during this archive operation. They are not reconstructed or guessed.

The repository's main branch was not modified. This archive is on its own branch.
