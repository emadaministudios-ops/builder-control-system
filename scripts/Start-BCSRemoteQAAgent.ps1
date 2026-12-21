param(
    [Parameter(Mandatory=$true)][string]$ApiBaseUrl,
    [Parameter(Mandatory=$true)][string]$TokenFile,
    [Parameter(Mandatory=$true)][string]$PythonExe,
    [string]$DockerImage = "bcs-qa-python:3.14",
    [string]$ArtifactRoot = "E:\Documents\BCS-Generated-Projects\remote-artifacts"
)
$ErrorActionPreference = "Stop"
$agent = Join-Path $PSScriptRoot "bcs_remote_qa_agent.py"
if (-not (Test-Path -LiteralPath $TokenFile -PathType Leaf)) { throw "Remote QA token file is missing." }
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { throw "Python executable was not found." }
$env:BCS_REMOTE_QA_API_BASE_URL = $ApiBaseUrl
$env:BCS_REMOTE_QA_AGENT_TOKEN_FILE = (Resolve-Path -LiteralPath $TokenFile).Path
$env:BCS_REMOTE_QA_DOCKER_IMAGE = $DockerImage
$env:BCS_REMOTE_QA_ALLOWED_EXECUTABLES = "python"
$env:BCS_REMOTE_QA_ARTIFACT_ROOT = $ArtifactRoot
& $PythonExe $agent
exit $LASTEXITCODE
