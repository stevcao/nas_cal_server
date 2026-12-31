$ErrorActionPreference = 'Stop'
$setupArgs = $args

function Update-CommandPath {
    $env:Path = @(
        $env:Path
        [Environment]::GetEnvironmentVariable('Path', 'User')
        [Environment]::GetEnvironmentVariable('Path', 'Machine')
        "$env:LOCALAPPDATA\Microsoft\WinGet\Links"
    ) -join ';'
}

function Install-Package([string]$id) {
    if (-not (Get-Command winget.exe -ErrorAction SilentlyContinue)) {
        throw 'WinGet is unavailable. Install Microsoft App Installer, then rerun this script.'
    }
    & winget.exe install --id $id --exact --source winget --scope user --accept-package-agreements --accept-source-agreements --disable-interactivity
    if ($LASTEXITCODE -ne 0) { throw "WinGet could not install $id (exit $LASTEXITCODE)." }
    Update-CommandPath
}

function Find-Python {
    $installed = @(
        "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe"
        @(Get-Command python.exe -All -ErrorAction SilentlyContinue |
            Where-Object { $_.Source -notlike '*\Microsoft\WindowsApps\python.exe' } |
            ForEach-Object { $_.Source })
    )
    $launcher = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($launcher) {
        $fromLauncher = & $launcher.Source -3 -c 'import sys; print(sys.executable)' 2>$null
        if ($LASTEXITCODE -eq 0) { $installed += $fromLauncher }
    }
    foreach ($candidate in $installed) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            & $candidate -c 'import sys; sys.exit(not ((3, 11) <= sys.version_info[:2] <= (3, 13)))'
            if ($LASTEXITCODE -eq 0) { return $candidate }
        }
    }
}

try {
    Update-CommandPath
    $python = Find-Python
    if (-not $python) {
        Install-Package 'Python.Python.3.12'
        $python = Find-Python
    }
    if (-not $python) { throw 'Python was not detected after installation.' }
    if ((-not $setupArgs -or $setupArgs[0] -eq 'install') -and
        (-not (Get-Command ffmpeg.exe -ErrorAction SilentlyContinue) -or
         -not (Get-Command ffprobe.exe -ErrorAction SilentlyContinue))) {
        Install-Package 'Gyan.FFmpeg'
    }
    & $python (Join-Path $PSScriptRoot 'worker_setup.py') @setupArgs
    exit $LASTEXITCODE
} catch {
    Write-Error $_.Exception.Message -ErrorAction Continue
    exit 1
}
