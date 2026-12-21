"""Tests for the outbound PC QA agent's durable project artifact copy."""
from __future__ import annotations

from pathlib import Path
import zipfile

import pytest

from scripts.bcs_remote_qa_agent import _persist_artifact, safe_extract_archive


def test_remote_qa_agent_keeps_verified_project_archive_and_workspace(tmp_path):
    archive = tmp_path / "project.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("README.md", "# generated project\n")
        bundle.writestr("src/main.py", "print('hello')\n")
    workspace = tmp_path / "workspace"
    safe_extract_archive(archive, workspace)

    job = {
        "integration_id": "build-job_123",
        "commit_sha": "a" * 40,
        "job_id": "job_123",
    }
    destination = _persist_artifact(tmp_path / "artifacts", job, archive, workspace)

    assert (destination / "project.zip").is_file()
    assert (destination / "workspace" / "README.md").read_text(encoding="utf-8") == "# generated project\n"
    assert (destination / "workspace" / "src" / "main.py").is_file()
    assert (destination / "artifact.json").is_file()


def test_remote_qa_agent_refuses_path_like_integration_ids(tmp_path):
    archive = tmp_path / "project.zip"
    archive.write_bytes(b"not-used")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    job = {"integration_id": "../escape", "commit_sha": "b" * 40}
    with pytest.raises(RuntimeError, match="integration identifier"):
        _persist_artifact(tmp_path / "artifacts", job, archive, workspace)
