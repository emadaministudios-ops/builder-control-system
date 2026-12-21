param(
    [Parameter(Mandatory=$true)][string]$ApiBaseUrl,
    [Parameter(Mandatory=$true)][string]$TokenFile,
    [string]$PythonExe = (Get-Command python -ErrorAction Stop).Source,
    [string]$DockerImage = "bcs-qa-python:3.14",
    [string]$ArtifactRoot = "E:\Documents\BCS-Generated-Projects\remote-artifacts"
)
$ErrorActionPreference = "Stop"
$launcher = Join-Path $PSScriptRoot "Start-BCSRemoteQAAgent.ps1"
if (-not (Test-Path -LiteralPath $TokenFile -PathType Leaf)) { throw "Create the dedicated worker token file before installing the task." }
if (-not (Test-Path -LiteralPath $PythonExe -PathType Leaf)) { throw "Python executable was not found." }
$docker = Get-Command docker -ErrorAction Stop
& $docker.Source image inspect $DockerImage *> $null
if ($LASTEXITCODE -ne 0) { throw "Docker image '$DockerImage' is not present locally. Build it with Dockerfile.qa first." }
$user = "$env:USERDOMAIN\$env:USERNAME"
$escapedLauncher = '"' + $launcher + '"'
$escapedApi = '"' + $ApiBaseUrl + '"'
$escapedToken = '"' + (Resolve-Path -LiteralPath $TokenFile).Path + '"'
$escapedPython = '"' + (Resolve-Path -LiteralPath $PythonExe).Path + '"'
$escapedImage = '"' + $DockerImage + '"'
$escapedArtifactRoot = '"' + $ArtifactRoot + '"'
$taskArgs = "-NoProfile -ExecutionPolicy Bypass -File $escapedLauncher -ApiBaseUrl $escapedApi -TokenFile $escapedToken -PythonExe $escapedPython -DockerImage $escapedImage -ArtifactRoot $escapedArtifactRoot"
$action = New-ScheduledTaskAction -Execute (Join-Path $PSHOME 'powershell.exe') -Argument $taskArgs
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Days 0) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable
$task = New-ScheduledTask -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description "Outbound-only BCS remote executable QA agent"
Register-ScheduledTask -TaskName "BCS Remote QA Agent" -InputObject $task -Force | Out-Null
Start-ScheduledTask -TaskName "BCS Remote QA Agent"
Write-Output "Installed and started the per-user BCS Remote QA Agent scheduled task."
