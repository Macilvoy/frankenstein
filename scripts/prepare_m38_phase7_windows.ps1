# M38: create a safe, reproducible Phase 7 benchmark workspace.
# Synthetic fixtures only; no repository files or private data are copied.
[CmdletBinding()]
param(
 [Parameter(Mandatory=$true)][ValidatePattern('^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$')][string]$ExperimentId,
 [Parameter(Mandatory=$true)][ValidateNotNullOrEmpty()][string]$HermesModelId,
 [Parameter(Mandatory=$true)][ValidateNotNullOrEmpty()][string]$OmpModelId,
 [string]$OutputDirectory = ".\phase7-evaluation",
 [ValidateRange(1,100000)][int]$MaxRuns = 12
)
$ErrorActionPreference="Stop"
$Root=[System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot ".."))
$Python=Join-Path $Root ".venv\Scripts\python.exe"
$Frank=Join-Path $Root ".venv\Scripts\frank.exe"
$Output=[System.IO.Path]::GetFullPath((Join-Path $Root $OutputDirectory))
$Fixtures=Join-Path $Output "fixtures"
$RoutesFile=Join-Path $Output "routes.json"
$ExperimentFile=Join-Path $Output "experiment.json"
function Invoke-FrankJson {
 param([string[]]$Arguments)
 $Raw=(& $Frank @Arguments | Out-String)
 if($LASTEXITCODE -ne 0){throw "frank $($Arguments -join ' ') failed with exit code $LASTEXITCODE."}
 try{return ($Raw | ConvertFrom-Json -ErrorAction Stop)}catch{throw "frank $($Arguments -join ' ') did not return valid JSON."}
}
if(-not(Test-Path -LiteralPath $Python -PathType Leaf)){throw "Project Python not found: $Python"}
if(-not(Test-Path -LiteralPath $Frank -PathType Leaf)){throw "frank CLI not found. Install the project into .venv first."}
if(Test-Path -LiteralPath $Output){throw "Refusing to overwrite existing workspace: $Output"}
if($HermesModelId.Length -gt 256 -or $OmpModelId.Length -gt 256){throw "Model IDs must be at most 256 characters."}
if($HermesModelId -match '[\x00-\x1f\x7f]' -or $OmpModelId -match '[\x00-\x1f\x7f]'){throw "Model IDs must not contain control characters."}
$Utf8NoBom = New-Object -TypeName System.Text.UTF8Encoding -ArgumentList $false
$Version="2026-12-24.v1"
$Ids=@("frankenstein.repo.architecture-audit","frankenstein.repo.regression-triage","frankenstein.repo.targeted-implementation","frankenstein.repo.test-failure-triage","frankenstein.repo.documentation-sync","frankenstein.control.operator-workflow")
$Specs=@(
 @{id="architecture-audit";workload=$Ids[0];prompt="Review the supplied fictional repository evidence. Identify inconsistencies between implementation, architecture, and roadmap. Separate facts from hypotheses and cite only supplied evidence.";file="architecture.md";content="Synthetic fixture: a fictional application has a single local coordinator. The operator guide says background execution is disabled by default. The architecture note says a background worker starts automatically. No deployment evidence is supplied."},
 @{id="regression-triage";workload=$Ids[1];prompt="Triage the supplied fictional regression report. Explain the narrowest supported root cause, distinguish evidence from hypotheses, and propose a minimal safe fix plus a regression test.";file="failure.txt";content="Synthetic test report: test_claim_rejects_expired_lease failed. Expected: claim rejected. Actual: claim succeeded. A nearby test confirms lease expiry is calculated using a monotonic clock. No source code is supplied."},
 @{id="targeted-implementation";workload=$Ids[2];prompt="Design a bounded implementation for the fictional requirement using only the supplied contracts. State validation, failure behavior, tests, and documentation changes. Do not claim code was changed.";file="requirement.md";content="Synthetic requirement: add an export operation writing a JSON report to a caller-selected new file. Reject existing destinations, symlinks, invalid UTF-8, and reports larger than 1 MiB. Preserve the original report on every failure."},
 @{id="test-failure-triage";workload=$Ids[3];prompt="Turn the supplied fictional test summary into an ordered repair and verification plan. Keep failures, skips, and unrun tests distinct. Avoid redundant test loops.";file="tests.txt";content="Synthetic test summary: 2 failures in report serialization; 14 passed; 3 skipped due unavailable optional dependency; integration suite not run. Both failures mention stable ordering of JSON keys."},
 @{id="documentation-sync";workload=$Ids[4];prompt="Audit the supplied fictional documentation fragments for contradictions. Produce precise corrections and label implemented, deferred, and unverified claims separately.";file="docs.md";content="Synthetic docs: README says export feature is available. Architecture says export feature is planned but not implemented. Operations says export feature is disabled pending security review. No code or release evidence is supplied."},
 @{id="operator-workflow";workload=$Ids[5];prompt="Given the supplied fictional operation state, describe safe operator actions. Do not cancel running work or reconcile without authoritative process evidence.";file="operation.json";content='{"operation_id":"op-synthetic-01","state":"running","last_event_sequence":8,"native_process":{"pid":4242,"status":"unknown"},"lease":{"expires_at":"unknown"}}'}
)
New-Item -ItemType Directory -Path $Fixtures -Force | Out-Null
foreach($Spec in $Specs){
 $Fixture=[ordered]@{fixture_id=("m38-"+$Spec.id);workload_id=$Spec.workload;dataset_version=$Version;prompt=$Spec.prompt;context_files=@($Spec.file)}
 [System.IO.File]::WriteAllText((Join-Path $Fixtures ($Fixture.fixture_id+".json")), ($Fixture | ConvertTo-Json -Depth 8), $Utf8NoBom)
 [System.IO.File]::WriteAllText((Join-Path $Fixtures $Spec.file), $Spec.content, $Utf8NoBom)
}
$Routes=[ordered]@{
 baseline=@{harness_id="hermes";model_id=$HermesModelId;execution_mode="local"}
 candidate=@{harness_id="omp";model_id=$OmpModelId;execution_mode="local"}
}
[System.IO.File]::WriteAllText($RoutesFile, ($Routes | ConvertTo-Json -Depth 8), $Utf8NoBom)
Push-Location $Root
try{
 $FixturePins=Invoke-FrankJson @("evaluation","fixtures","fingerprints","--directory",$Fixtures)
 $RoutePins=Invoke-FrankJson @("evaluation","routes","fingerprints","--routes",$RoutesFile)
 $VariantPins=@()
 $VariantPins+=,@("baseline",[string]$RoutePins.variant_fingerprints.baseline)
 $VariantPins+=,@("candidate",[string]$RoutePins.variant_fingerprints.candidate)
 $FixturePinPairs=@();foreach($Pin in $FixturePins.fixture_fingerprints){$FixturePinPairs+=,@([string]$Pin[0],[string]$Pin[1])}
 $WorkloadPairs=@();foreach($Pair in $FixturePins.workload_versions){$WorkloadPairs+=,@([string]$Pair[0],[string]$Pair[1])}
 $Definition=[ordered]@{
  experiment_id=$ExperimentId
  objective="Compare native Hermes and OMP execution on a fixed synthetic Frankenstein workload set."
  hypothesis="The OMP route can complete the same pinned workload set with no material quality regression relative to Hermes."
  baseline_variant="baseline"
  comparison_variants=@("candidate")
  variant_fingerprints=$VariantPins
  fixture_fingerprints=$FixturePinPairs
  variable_under_test="native_harness"
  control_conditions=@("same six workload versions","same immutable synthetic fixture set","same local execution mode","same run timeout")
  workload_versions=$WorkloadPairs
  metric_names=@("success_rate","duration_ms","quality_score","estimated_cost_usd")
  success_criteria=@("All completed runs have terminal durable records.","Human reviewers assess every acceptance criterion.","Candidate quality does not regress against the baseline.")
  regression_criteria=@("No unresolved native execution is retried.","No missing telemetry is represented as zero.","No private data is sent to a cloud route.")
  max_runs=$MaxRuns
  rollback_strategy="Keep existing routing unchanged; discard the candidate recommendation if any gate fails."
  created_at=[DateTime]::UtcNow.ToString("o")
 }
 [System.IO.File]::WriteAllText($ExperimentFile, ($Definition | ConvertTo-Json -Depth 12), $Utf8NoBom)
 & $Frank evaluation experiments create $ExperimentFile
 if($LASTEXITCODE -ne 0){throw "Experiment persistence failed with exit code $LASTEXITCODE."}
}finally{Pop-Location}
Write-Host ""
Write-Host "M38 benchmark workspace prepared." -ForegroundColor Green
Write-Host ("Fixtures:   "+$Fixtures)
Write-Host ("Routes:     "+$RoutesFile)
Write-Host ("Experiment: "+$ExperimentFile)
Write-Host ("Next: .\scripts\accept_m37_phase7_windows.ps1 -ExperimentId "+$ExperimentId+" -FixtureDirectory "+$Fixtures+" -RoutesFile "+$RoutesFile)
Write-Host "Synthetic comparison only; representative repository-quality evidence and human review remain required."
