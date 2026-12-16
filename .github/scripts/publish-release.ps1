#Requires -Version 7.3
param(
    [Parameter(Mandatory)][long]$RunId,
    [Parameter(Mandatory)][string]$Version
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$repo = 'equinor/ai-platform-actions'
$api = "repos/$repo/actions/runs/$RunId"
$run = gh api $api | ConvertFrom-Json
if ($run.event -ne 'workflow_dispatch' -or $run.head_branch -ne 'main' -or
    $run.path -ne '.github/workflows/release.yaml' -or $run.head_repository.full_name -ne $repo -or
    $run.conclusion -eq 'cancelled') {
    throw "Run $RunId is not a valid Release dispatch from main."
}
$prepared = gh api "$api/jobs" --jq '.jobs[] | select(.name == "prepare") | .conclusion'
if ($prepared -ne 'success') {
    throw "Wait for the prepare job in run $RunId to succeed before publishing."
}

$directory = New-Item -ItemType Directory -Path (Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid()))
$record = Join-Path $directory.FullName 'release.json'
$previousRun = $env:GITHUB_RUN_ID
try {
    gh run download $RunId --repo $repo --name release-record --dir $directory.FullName
    $release = Get-Content -Raw $record | ConvertFrom-Json
    if ($release.version -cne $Version -or $release.run_id -ne $RunId) {
        throw "The record does not match $Version from run $RunId."
    }
    $env:GITHUB_RUN_ID = "$RunId"
    python "$PSScriptRoot/release.py" publish $record
} finally {
    $env:GITHUB_RUN_ID = $previousRun
    if (Test-Path -LiteralPath $record) { Remove-Item -LiteralPath $record }
    Remove-Item -LiteralPath $directory.FullName
}
