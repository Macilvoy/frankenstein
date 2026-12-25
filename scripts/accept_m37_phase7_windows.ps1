# M37 Phase 7 target-Windows native evaluation acceptance.
# Run from the Frankenstein repository root:
#   .\scripts\accept_m37_phase7_windows.ps1 -ExperimentId <id> -FixtureDirectory .\evaluation-fixtures -RoutesFile .\evaluation-routes.json -Variant candidate
#
# This is an explicit foreground benchmark. It never changes production routing,
# starts a worker, retries an uncertain native dispatch, or stores prompts/raw output.

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][ValidateNotNullOrEmpty()][string]$ExperimentId,
    [Parameter(Mandatory = $true)][ValidateNotNullOrEmpty()][string]$FixtureDirectory,
    [Parameter(Mandatory = $true)][ValidateNotNullOrEmpty()][string]$RoutesFile,
    [Parameter(Mandatory = $true)][ValidateNotNullOrEmpty()][string]$Variant,
    [ValidateRange(1, 100)][int]$RunsPerWorkload = 1,
    [ValidateRange(1, 86400)][int]$TimeoutSeconds = 1800
)

$ErrorActionPreference = "Stop"
$RepositoryRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
$Python = Join-Path $RepositoryRoot ".venv\Scripts\python.exe"
$Frank = Join-Path $RepositoryRoot ".venv\Scripts\frank.exe"
$FixturePath = [System.IO.Path]::GetFullPath((Join-Path $RepositoryRoot $FixtureDirectory))
$RoutesPath = [System.IO.Path]::GetFullPath((Join-Path $RepositoryRoot $RoutesFile))
$PassedStages = [System.Collections.Generic.List[string]]::new()
$FailedStage = $null

function Invoke-FrankStage {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string[]]$Arguments
    )

    Write-Host ""
    Write-Host ("=" * 78) -ForegroundColor DarkCyan
    Write-Host ("M37 PHASE 7: " + $Name) -ForegroundColor Cyan
    Write-Host ("Command: " + $Frank + " " + ($Arguments -join " "))
    Write-Host ("=" * 78) -ForegroundColor DarkCyan

    & $Frank @Arguments
    $ExitCode = $LASTEXITCODE
    if ($ExitCode -ne 0) {
        $script:FailedStage = $Name
        throw "Stage '$Name' failed with exit code $ExitCode. No later stage was started."
    }

    $script:PassedStages.Add($Name)
    Write-Host ("PASSED: " + $Name) -ForegroundColor Green
}

try {
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
        throw "Project virtual-environment Python was not found: $Python"
    }
    if (-not (Test-Path -LiteralPath $Frank -PathType Leaf)) {
        throw "The installed frank CLI was not found: $Frank. Install the project into .venv first."
    }
    if (-not (Test-Path -LiteralPath $FixturePath -PathType Container)) {
        throw "Fixture directory was not found: $FixturePath"
    }
    if (-not (Test-Path -LiteralPath $RoutesPath -PathType Leaf)) {
        throw "Route configuration was not found: $RoutesPath"
    }

    Push-Location $RepositoryRoot
    try {
        Write-Host "Python:" -ForegroundColor Cyan
        & $Python --version
        if ($LASTEXITCODE -ne 0) { throw "The project Python interpreter failed." }

        Invoke-FrankStage -Name "Fingerprint local executable fixtures" -Arguments @(
            "evaluation", "fixtures", "fingerprints", "--directory", $FixturePath
        )
        Invoke-FrankStage -Name "Fingerprint explicit native routes" -Arguments @(
            "evaluation", "routes", "fingerprints", "--routes", $RoutesPath
        )
        Invoke-FrankStage -Name "Run pinned foreground Hermes/OMP experiment" -Arguments @(
            "evaluation", "experiments", "run", $ExperimentId,
            "--fixtures", $FixturePath,
            "--routes", $RoutesPath,
            "--runs-per-workload", [string]$RunsPerWorkload,
            "--timeout", [string]$TimeoutSeconds
        )
        Invoke-FrankStage -Name "Inspect durable run reservations" -Arguments @(
            "evaluation", "experiments", "runs", $ExperimentId
        )
        Invoke-FrankStage -Name "Inspect persisted samples for selected variant" -Arguments @(
            "evaluation", "experiments", "samples", $ExperimentId,
            "--variant", $Variant
        )
    }
    finally {
        Pop-Location
    }

    Write-Host ""
    Write-Host ("=" * 78) -ForegroundColor Green
    Write-Host "M37 PHASE 7 NATIVE EVALUATION ACCEPTANCE PASSED" -ForegroundColor Green
    foreach ($Stage in $PassedStages) {
        Write-Host ("  PASS  " + $Stage) -ForegroundColor Green
    }
    Write-Host "Next: complete the documented human-review and evidence-completeness checks."
    Write-Host "No routing promotion or activation was performed."
    Write-Host ("=" * 78) -ForegroundColor Green
}
catch {
    Write-Host ""
    Write-Host "M37 PHASE 7 NATIVE EVALUATION ACCEPTANCE NOT COMPLETE" -ForegroundColor Red
    foreach ($Stage in $PassedStages) {
        Write-Host ("  PASS  " + $Stage) -ForegroundColor Green
    }
    if ($FailedStage) {
        Write-Host ("  FAIL  " + $FailedStage) -ForegroundColor Red
    }
    Write-Host ("Reason: " + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
