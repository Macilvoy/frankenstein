# M35.6 target-Windows release acceptance.
# Run from the Frankenstein repository root:
#   .\scripts\accept_m35_6_windows.ps1
#
# This script uses only the local Python environment, local PostgreSQL, and
# already configured Hermes/OMP installations. It does not install or call
# paid services, hosted models, hosted runners, or external APIs.

$ErrorActionPreference = "Stop"
$Python = Join-Path $PSScriptRoot "..\.venv\Scripts\python.exe"
$Python = [System.IO.Path]::GetFullPath($Python)

if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Project virtual-environment Python was not found: $Python"
}

$script:OriginalEnvironment = @{}
foreach ($Variable in @(
    "FRANKENSTEIN_POSTGRES_INTEGRATION",
    "FRANKENSTEIN_REAL_HARNESS_INTEGRATION",
    "FRANKENSTEIN_REAL_HARNESS_SESSION_INTEGRATION",
    "FRANKENSTEIN_REAL_HARNESS",
    "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS",
    "FRANKENSTEIN_PLAYWRIGHT_EXECUTABLE_PATH"
)) {
    $script:OriginalEnvironment[$Variable] = [Environment]::GetEnvironmentVariable($Variable, "Process")
}

$script:FailedStage = $null
$script:PassedStages = [System.Collections.Generic.List[string]]::new()

function Invoke-Stage {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][string[]]$Arguments
    )

    Write-Host ""
    Write-Host ("=" * 78) -ForegroundColor DarkCyan
    Write-Host ("M35.6 ACCEPTANCE: " + $Name) -ForegroundColor Cyan
    Write-Host ("Command: " + $Python + " " + ($Arguments -join " "))
    Write-Host ("=" * 78) -ForegroundColor DarkCyan

    & $Python @Arguments
    $Code = $LASTEXITCODE
    if ($Code -ne 0) {
        $script:FailedStage = $Name
        Write-Host ("FAILED: " + $Name + " (exit " + $Code + ")") -ForegroundColor Red
        throw "Acceptance stopped at '$Name'. Earlier stages passed; fix this stage and rerun."
    }

    $script:PassedStages.Add($Name)
    Write-Host ("PASSED: " + $Name) -ForegroundColor Green
}

try {
    Write-Host "Stage 0/4 - local prerequisites" -ForegroundColor Cyan
    & $Python --version
    if ($LASTEXITCODE -ne 0) { throw "The project Python interpreter failed." }

    & $Python -c "import playwright, psycopg; print('Playwright and psycopg imports: OK')"
    if ($LASTEXITCODE -ne 0) {
        throw "Missing test dependencies. Run: .\.venv\Scripts\python.exe -m pip install -e '.[dev,postgres,windows-service]'"
    }

    $BraveCandidates = @(
        (Join-Path $env:ProgramFiles "BraveSoftware\Brave-Browser\Application\brave.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "BraveSoftware\Brave-Browser\Application\brave.exe"),
        (Join-Path $env:LOCALAPPDATA "BraveSoftware\Brave-Browser\Application\brave.exe")
    )
    $BravePath = $BraveCandidates | Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } | Select-Object -First 1
    if ($BravePath) {
        $env:FRANKENSTEIN_PLAYWRIGHT_EXECUTABLE_PATH = $BravePath
        Write-Host ("Using installed Brave browser: " + $BravePath) -ForegroundColor Green
    } else {
        Write-Host "Brave was not found; installing Playwright Chromium fallback." -ForegroundColor Yellow
        Invoke-Stage -Name "Install local Chromium runtime" -Arguments @(
            "-m", "playwright", "install", "chromium"
        )
    }

    Invoke-Stage -Name "Browser and authenticated dashboard acceptance" -Arguments @(
        "-m", "pytest", "-vv", "-s", "--tb=short",
        "tests/test_control_http.py",
        "tests/test_dashboard_browser.py"
    )

    Write-Host ""
    Write-Host "Stage 2/4 - isolated-schema PostgreSQL integration" -ForegroundColor Cyan
    $env:FRANKENSTEIN_POSTGRES_INTEGRATION = "1"
    $env:FRANKENSTEIN_REAL_HARNESS_INTEGRATION = "0"
    $env:FRANKENSTEIN_REAL_HARNESS_SESSION_INTEGRATION = "0"

    Invoke-Stage -Name "PostgreSQL worker, control, and project-authorization integration" -Arguments @(
        "-m", "pytest", "-vv", "-s", "--tb=short",
        "tests/test_live_postgres_worker_integration.py",
        "tests/test_live_postgres_control_operations.py",
        "tests/test_live_postgres_project_authorization_integration.py"
    )

    Write-Host ""
    Write-Host "Stage 3/4 - real worker-dispatched native harness acceptance" -ForegroundColor Cyan
    foreach ($Harness in @("hermes", "omp")) {
        $env:FRANKENSTEIN_REAL_HARNESS_INTEGRATION = "1"
        $env:FRANKENSTEIN_REAL_HARNESS = $Harness
        if ($Harness -eq "hermes") {
            $env:FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS = "420"
        } else {
            $env:FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS = "660"
        }

        Invoke-Stage -Name ("PostgreSQL -> WorkerService -> " + $Harness + " -> persisted result") -Arguments @(
            "-m", "pytest", "-vv", "-s", "--tb=short",
            "tests/test_live_postgres_worker_integration.py::test_worker_service_executes_real_harness_and_persists_result"
        )
    }

    Write-Host ""
    Write-Host ("=" * 78) -ForegroundColor Green
    Write-Host "M35.6 TARGET-WINDOWS ACCEPTANCE PASSED" -ForegroundColor Green
    foreach ($Stage in $script:PassedStages) {
        Write-Host ("  PASS  " + $Stage) -ForegroundColor Green
    }
    Write-Host "Both configured native harnesses completed worker-dispatched tasks with persisted results."
    Write-Host "Live integration tests use isolated, randomly named schemas and remove them after each run."
    Write-Host ("=" * 78) -ForegroundColor Green
}
catch {
    Write-Host ""
    Write-Host "M35.6 TARGET-WINDOWS ACCEPTANCE NOT COMPLETE" -ForegroundColor Red
    foreach ($Stage in $script:PassedStages) {
        Write-Host ("  PASS  " + $Stage) -ForegroundColor Green
    }
    if ($script:FailedStage) {
        Write-Host ("  FAIL  " + $script:FailedStage) -ForegroundColor Red
    }
    Write-Host ("Reason: " + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
finally {
    foreach ($Variable in $script:OriginalEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable(
            $Variable,
            $script:OriginalEnvironment[$Variable],
            [System.EnvironmentVariableTarget]::Process
        )
    }
}
