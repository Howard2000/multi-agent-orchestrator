# Manually dispatch a spec to Codex (bootstrap stand-in for the orchestrator).
# Usage:
#   scripts\dispatch.ps1 -Name M1-01 -PromptFile specs\M1-01-config-taskspec.md [-Model gpt-6-astra] [-Effort medium]
#   scripts\dispatch.ps1 -Name M1-01 -PromptFile feedback.md -Resume <session-id>
# Output: .codex-runs\<Name>\r<N>.jsonl, r<N>.final.md, session.txt
param(
    [Parameter(Mandatory)] [string] $Name,
    [Parameter(Mandatory)] [string] $PromptFile,
    [string] $Model = "gpt-6.2-sol",
    [string] $Effort = "medium",
    [string] $Resume = "",
    # Process env first, then the user-level value: sessions started before the variable
    # was set do not inherit it, and silently falling back to plain `codex` picks another
    # Codex home whose sandbox capability SIDs may lack write ACEs on this tree.
    [string] $Wrapper = $(
        if ($env:ORCH_CODEX_WRAPPER) { $env:ORCH_CODEX_WRAPPER }
        elseif ([Environment]::GetEnvironmentVariable("ORCH_CODEX_WRAPPER", "User")) {
            [Environment]::GetEnvironmentVariable("ORCH_CODEX_WRAPPER", "User") }
        else { "codex" })
)
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$runDir = Join-Path $repo ".codex-runs\$Name"
New-Item -ItemType Directory -Force $runDir | Out-Null
$round = (Get-ChildItem $runDir -Filter "r*.jsonl" -ErrorAction SilentlyContinue).Count + 1
$jsonl = Join-Path $runDir "r$round.jsonl"
$final = Join-Path $runDir "r$round.final.md"

$prompt = Get-Content -Raw -Encoding utf8 (Join-Path $repo $PromptFile)
if (-not $Resume) {
    $prompt = "Implement the task below in the repository at $repo. Follow specs/_conventions.md.`n`n" + $prompt
}

$common = @("--skip-git-repo-check", "--json", "-m", $Model,
            "-c", "model_reasoning_effort=$Effort", "-c", "sandbox_mode=workspace-write", "-o", $final)
if ($Resume) { $cmdArgs = @("exec", "resume") + $common + @($Resume, "-") }
else         { $cmdArgs = @("exec") + $common + @("--cd", $repo, "-") }

# UTF-8 without BOM on stdin
$OutputEncoding = New-Object System.Text.UTF8Encoding $false
# PS 5.1 turns native stderr lines into ErrorRecords; with "Stop" that kills this script mid-run.
$ErrorActionPreference = "Continue"
$sw = [Diagnostics.Stopwatch]::StartNew()
$prompt | & $Wrapper @cmdArgs 2>$null | Out-File -Encoding utf8 $jsonl
$code = $LASTEXITCODE
$sw.Stop()

$events = Get-Content $jsonl | ForEach-Object { try { $_ | ConvertFrom-Json } catch {} }
$sid = ($events | Where-Object { $_.type -eq "thread.started" } | Select-Object -First 1).thread_id
if ($sid) { Set-Content -Encoding utf8 (Join-Path $runDir "session.txt") $sid }
$usage = $events | Where-Object { $_.type -eq "turn.completed" } | ForEach-Object { $_.usage }
$tin = ($usage | Measure-Object input_tokens -Sum).Sum
$tout = ($usage | Measure-Object output_tokens -Sum).Sum
"round=$round exit=$code wrapper=$Wrapper session=$sid model=$Model effort=$Effort tokens_in=$tin tokens_out=$tout seconds=$([int]$sw.Elapsed.TotalSeconds)"
"--- final message ($final):"
Get-Content -Encoding utf8 $final -ErrorAction SilentlyContinue
