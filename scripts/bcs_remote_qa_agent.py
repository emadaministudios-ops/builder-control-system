"""Outbound-only BCS remote QA agent. No inbound listener or Docker socket exposure."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import zipfile

MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
MAX_ARCHIVE_FILES = 10000
MAX_CHECK_OUTPUT = 65536


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _request(base: str, token: str, path: str, *, method="GET", body=None, timeout=30):
    data = None if body is None else json.dumps(body, separators=(",", ":")).encode("utf-8")
    request = Request(base.rstrip("/") + path, data=data, method=method, headers={
        "Authorization": "Bearer " + token,
        "Accept": "application/json",
        "Content-Type": "application/json",
    })
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(2 * 1024 * 1024 + 1)
            if len(raw) > 2 * 1024 * 1024:
                raise RuntimeError("API response exceeded the configured size limit.")
            return None if not raw else json.loads(raw.decode("utf-8"))
    except HTTPError as exc:
        raise RuntimeError(f"BCS API returned HTTP {exc.code} for {path}.") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("BCS API connection failed.") from exc


def _download(base: str, token: str, path: str, destination: Path):
    request = Request(base.rstrip("/") + path, headers={"Authorization": "Bearer " + token})
    try:
        with urlopen(request, timeout=60) as response, destination.open("wb") as output:
            total = 0
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ARCHIVE_BYTES:
                    raise RuntimeError("Integration archive exceeded the size limit.")
                output.write(chunk)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("Integration archive download failed.") from exc


def safe_extract_archive(archive_path: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    total = 0
    with zipfile.ZipFile(archive_path) as archive:
        entries = archive.infolist()
        if len(entries) > MAX_ARCHIVE_FILES:
            raise RuntimeError("Integration archive contains too many entries.")
        for item in entries:
            name = item.filename.replace("\\", "/")
            relative = PurePosixPath(name)
            if (not name or relative.is_absolute() or ".." in relative.parts
                or any(part in {"", "."} for part in relative.parts)
                or (relative.parts and ":" in relative.parts[0])):
                raise RuntimeError("Integration archive contains an unsafe path.")
            mode = (item.external_attr >> 16) & 0xFFFF
            if mode and (mode & 0o170000) == 0o120000:
                raise RuntimeError("Integration archive contains a symbolic link.")
            total += item.file_size
            if total > MAX_ARCHIVE_BYTES:
                raise RuntimeError("Integration archive expanded beyond the size limit.")
            target = destination.joinpath(*relative.parts)
            resolved = target.resolve()
            if destination.resolve() not in resolved.parents and resolved != destination.resolve():
                raise RuntimeError("Integration archive path escaped the workspace.")
        archive.extractall(destination)


def validate_command(argv, allowed_executables):
    if (not isinstance(argv, list) or not argv or len(argv) > 128
        or any(not isinstance(arg, str) or not arg or "\x00" in arg or len(arg) > 4096 for arg in argv)):
        raise RuntimeError("Trusted QA profile contains an invalid argument vector.")
    if Path(argv[0]).name.lower() not in allowed_executables:
        raise RuntimeError("Trusted QA executable is not in the local allowlist.")
    if any(arg in {"-c", "--command", "-lc", "/c"} for arg in argv[1:]):
        raise RuntimeError("Shell command execution is not permitted in QA profiles.")
    return argv


def run_check(docker: str, image: str, workspace: Path, argv, timeout_seconds: int):
    command = [docker, "run", "--rm", "--network", "none", "--read-only",
               "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m", "--cap-drop", "ALL",
               "--security-opt", "no-new-privileges", "--pids-limit", "128",
               "--memory", "512m", "--cpus", "1",
               "--mount", f"type=bind,source={workspace},target=/workspace,readonly",
               "--workdir", "/workspace", image, *argv]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout_seconds,
                                check=False, shell=False)
        return {"exit_code": result.returncode, "stdout": result.stdout[-MAX_CHECK_OUTPUT:],
                "stderr": result.stderr[-MAX_CHECK_OUTPUT:], "timed_out": False,
                "blocked": False, "reason": ""}
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return {"exit_code": None, "stdout": stdout[-MAX_CHECK_OUTPUT:],
                "stderr": stderr[-MAX_CHECK_OUTPUT:], "timed_out": True,
                "blocked": False, "reason": "QA command exceeded its execution timeout."}
    except OSError:
        return {"exit_code": None, "stdout": "", "stderr": "", "timed_out": False,
                "blocked": True, "reason": "Docker executable could not be started on the QA agent."}


def _persist_artifact(artifact_root: Path, job: dict, archive: Path, workspace: Path) -> Path:
    integration_id = job.get("integration_id")
    commit_sha = job.get("commit_sha")
    if not isinstance(integration_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", integration_id):
        raise RuntimeError("Remote QA job has an invalid integration identifier.")
    if not isinstance(commit_sha, str) or not re.fullmatch(r"[0-9a-f]{40}", commit_sha):
        raise RuntimeError("Remote QA job has an invalid commit identifier.")
    destination = artifact_root / integration_id / commit_sha
    destination.mkdir(parents=True, exist_ok=True)
    archive_target = destination / "project.zip"
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    if archive_target.exists():
        if hashlib.sha256(archive_target.read_bytes()).hexdigest() != digest:
            raise RuntimeError("A different project archive already exists for this integration commit.")
    else:
        shutil.copy2(archive, archive_target)
    workspace_target = destination / "workspace"
    if not workspace_target.exists():
        shutil.copytree(workspace, workspace_target)
    metadata = {
        "integration_id": integration_id,
        "commit_sha": commit_sha,
        "job_id": job.get("job_id"),
        "archive_sha256": digest,
        "saved_at": utc_now(),
    }
    metadata_path = destination / "artifact.json"
    if not metadata_path.exists():
        metadata_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    return destination


def process_job(base, token, job, docker, image, allowed_executables, timeout_seconds, artifact_root=None):
    started = utc_now()
    checks = []
    with tempfile.TemporaryDirectory(prefix="bcs-remote-qa-") as folder:
        root = Path(folder)
        archive = root / "integration.zip"
        workspace = root / "workspace"
        try:
            _download(base, token, job["download_url"], archive)
            safe_extract_archive(archive, workspace)
            durable_artifact = (
                _persist_artifact(artifact_root, job, archive, workspace)
                if artifact_root is not None else None
            )
        except (RuntimeError, zipfile.BadZipFile, OSError) as exc:
            for check in job["checks"]:
                checks.append({"check_id": check["check_id"], "exit_code": None,
                               "stdout": "", "stderr": "", "timed_out": False,
                               "blocked": True, "reason": str(exc)[:1000]})
        else:
            for check in job["checks"]:
                _request(base, token, f"/v1/qa-agent/jobs/{job['job_id']}/heartbeat",
                         method="POST", body={"attempt": job["attempt"]})
                try:
                    argv = validate_command(check["argv"], allowed_executables)
                    result = run_check(docker, image, workspace, argv, timeout_seconds)
                except RuntimeError as exc:
                    result = {"exit_code": None, "stdout": "", "stderr": "", "timed_out": False,
                              "blocked": True, "reason": str(exc)[:1000]}
                checks.append({"check_id": check["check_id"], **result})
    payload = {"attempt": job["attempt"], "commit_sha": job["commit_sha"],
               "started_at": started, "finished_at": utc_now(), "checks": checks}
    result = _request(base, token, f"/v1/qa-agent/jobs/{job['job_id']}/result",
                      method="POST", body=payload)
    if 'durable_artifact' in locals() and durable_artifact is not None:
        (durable_artifact / ("qa-result-" + str(job["job_id"]) + ".json")).write_text(
            json.dumps({"submitted_at": utc_now(), "result": result}, indent=2),
            encoding="utf-8",
        )
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run BCS integration QA through a local Docker engine.")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    base = os.environ.get("BCS_REMOTE_QA_API_BASE_URL", "").strip()
    token_path = Path(os.environ.get("BCS_REMOTE_QA_AGENT_TOKEN_FILE", "")).expanduser()
    if not base.startswith("https://") or not token_path.is_file():
        raise SystemExit("Set an HTTPS API base URL and a readable agent token file.")
    token = token_path.read_text(encoding="utf-8").strip()
    if not token or any(char.isspace() for char in token):
        raise SystemExit("The remote QA agent token file is invalid.")
    docker = os.environ.get("BCS_DOCKER_EXECUTABLE", "docker")
    image = os.environ.get("BCS_REMOTE_QA_DOCKER_IMAGE", "bcs-qa-python:3.14")
    allowed = {item.strip().lower() for item in os.environ.get(
        "BCS_REMOTE_QA_ALLOWED_EXECUTABLES", "python,python3,pytest"
    ).split(",") if item.strip()}
    timeout_seconds = max(15, min(600, int(os.environ.get("BCS_REMOTE_QA_CHECK_TIMEOUT_SECONDS", "300"))))
    poll_seconds = max(2, min(60, int(os.environ.get("BCS_REMOTE_QA_POLL_SECONDS", "10"))))
    artifact_root = Path(os.environ.get(
        "BCS_REMOTE_QA_ARTIFACT_ROOT",
        "E:/Documents/BCS-Generated-Projects/remote-artifacts",
    )).expanduser()
    try:
        docker_check = subprocess.run([docker, "info", "--format", "{{.ServerVersion}}"],
                                      capture_output=True, text=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SystemExit("Local Docker engine is not ready; remote QA agent will not poll jobs.") from exc
    if docker_check.returncode != 0:
        raise SystemExit("Local Docker engine is not ready; remote QA agent will not poll jobs.")
    image_check = subprocess.run([docker, "image", "inspect", image],
                                  capture_output=True, text=True, timeout=30, check=False)
    if image_check.returncode != 0:
        raise SystemExit("The configured local QA image is missing; build it before starting the agent.")
    while True:
        response = _request(base, token, "/v1/qa-agent/jobs/next")
        job = response.get("job") if isinstance(response, dict) else None
        if job:
            try:
                process_job(base, token, job, docker, image, allowed, timeout_seconds, artifact_root)
                print(f"QA job {job['job_id']} finished.", flush=True)
            except RuntimeError as exc:
                print(f"QA job {job.get('job_id', 'unknown')} could not finish: {exc}", flush=True)
        if args.once:
            return 0
        time.sleep(poll_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
