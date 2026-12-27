param(
    [string]$Source = $env:ORCH_INSTALL_SOURCE,
    [switch]$NoSetup,
    [switch]$DryRun
)

function Install-Orch {
    param([string]$Source, [switch]$NoSetup, [switch]$DryRun)

    $ErrorActionPreference = 'Stop'
    $release = 'https://api.github.com/repos/Howard2000/multi-agent-orchestrator/releases/latest'
    $installer = 'https://astral.sh/uv/install.ps1'

    function Find-Program([string]$Name) {
        $program = Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue |
            Select-Object -First 1
        if ($program) { return $program.Source }
    }

    function Assert-OrchIdle([string]$ToolDir, [string]$Launcher) {
        $prefix = [IO.Path]::GetFullPath((Join-Path $ToolDir 'orch')).TrimEnd('\') + '\'
        $processes = Get-CimInstance Win32_Process -Property ProcessId,ParentProcessId,ExecutablePath,CommandLine
        $installed = @{}
        $parents = @{}
        foreach ($process in $processes) {
            $exe = $process.ExecutablePath
            $parents[$process.ProcessId] = $process.ParentProcessId
            if ($exe -and ($exe -eq $Launcher -or $exe.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase))) {
                $installed[$process.ProcessId] = $true
            }
        }
        $ignored = @{}
        $ancestor = [uint32]$PID
        while ($ancestor -and !$ignored[$ancestor]) {
            $ignored[$ancestor] = $true
            $ancestor = $parents[$ancestor]
        }
        $busy = foreach ($process in $processes) {
            if (!$ignored[$process.ProcessId] -and
                ($installed[$process.ProcessId] -or $installed[$process.ParentProcessId])) {
                "PID $($process.ProcessId) $($process.CommandLine) ($($process.ExecutablePath))"
            }
        }
        if ($busy) { throw ("Close these programs before installing orch: " + ($busy -join ' | ')) }
    }

    if ($DryRun) { Write-Host 'Dry run. No changes will be made.' }
    Write-Host 'Looking for uv on PATH.'
    $uv = Find-Program 'uv'
    if (!$uv) {
        Write-Host "Installing uv from $installer for this user."
        if (!$DryRun) {
            # Run the upstream installer in its own process so it cannot exit this shell.
            & "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass -Command (
                '$ErrorActionPreference = ''Stop''; irm https://astral.sh/uv/install.ps1 | iex'
            )
            if ($LASTEXITCODE -ne 0) { throw "uv installer failed (exit $LASTEXITCODE)." }
            $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
            $env:Path = "$userPath;$HOME\.local\bin;$env:Path"
            $uv = Find-Program 'uv'
            if (!$uv) { throw 'uv was installed but could not be found on PATH.' }
        }
    }

    if (!$Source) {
        Write-Host "Looking for a .whl in the latest GitHub release at $release"
        if ($DryRun) {
            $Source = '<latest release wheel URL>'
        } else {
            try {
                $latest = Invoke-RestMethod -Uri $release -UseBasicParsing
            } catch {
                throw "Could not get the latest GitHub release. Supply -Source with a wheel. $_"
            }
            $wheel = $latest.assets | Where-Object { $_.name -like '*.whl' } | Select-Object -First 1
            $Source = $wheel.browser_download_url
            if (!$Source) { throw 'No .whl in the latest GitHub release. Supply -Source with a wheel.' }
        }
    }
    if (!$DryRun) {
        if ($Source -notmatch '^(https?|file)://') {
            $file = Get-Item -LiteralPath $Source
            if ($file.PSIsContainer) { throw "Expected a wheel file: $Source" }
            $Source = ([uri]$file.FullName).AbsoluteUri
        }
        if (([uri]$Source).AbsolutePath -notlike '*.whl' -or $Source -match '\s') {
            throw "Expected a wheel file or URL: $Source"
        }
    }
    Write-Host 'Checking for running orch programs (uv tool dir and uv tool dir --bin).'
    $package = "orch[tui,app] @ $Source"
    if (!$DryRun) {
        $toolDir = & $uv tool dir
        if ($LASTEXITCODE -ne 0 -or !$toolDir) { throw 'uv tool dir failed.' }
        $bin = & $uv tool dir --bin
        if ($LASTEXITCODE -ne 0 -or !$bin) { throw 'uv tool dir --bin failed.' }
        $launcher = Join-Path $bin 'orch.exe'
        Assert-OrchIdle $toolDir $launcher
    }
    Write-Host "uv tool install --force --managed-python --python 3.14 '$package'"
    if (!$DryRun) {
        & $uv tool install --force --managed-python --python 3.14 $package
        if ($LASTEXITCODE -ne 0) {
            throw "uv tool install failed (exit $LASTEXITCODE). Close all orch programs and rerun this installer."
        }
    }
    Write-Host 'uv tool update-shell and add the tool bin directory to PATH for this session.'
    if (!$DryRun) {
        & $uv tool update-shell
        if ($LASTEXITCODE -ne 0) { throw "uv tool update-shell failed (exit $LASTEXITCODE)." }
        if (($env:Path -split ';')[0] -ne $bin) { $env:Path = "$bin;$env:Path" }
    }
    Write-Host 'orch --version'
    if (!$DryRun) {
        & $launcher --version
        if ($LASTEXITCODE -ne 0) { throw "orch --version failed (exit $LASTEXITCODE)." }
    }
    if (!$NoSetup) {
        Write-Host 'orch setup'
        if (!$DryRun) {
            & $launcher setup
            if ($LASTEXITCODE -ne 0) { throw "orch setup failed (exit $LASTEXITCODE)." }
        }
    }
    Write-Host 'Checking Git, a worker (Codex or Antigravity), and a planner (Claude Code or Antigravity).'
    $agy = Find-Program 'agy'
    if (!(Find-Program 'git')) { Write-Host 'Missing Git: https://git-scm.com/download/win' }
    if (!$agy -and !(Find-Program 'codex')) {
        Write-Host 'Missing worker: Codex https://developers.openai.com/codex/cli/ or Antigravity https://antigravity.google/download'
    }
    if (!$agy -and !(Find-Program 'claude')) {
        Write-Host 'Missing planner: Claude Code https://code.claude.com/docs/en/quickstart or Antigravity https://antigravity.google/download'
    }
}

# An uncaught terminating error sets a nonzero status for -File. Never exit an iex caller.
Install-Orch -Source $Source -NoSetup:$NoSetup -DryRun:$DryRun
