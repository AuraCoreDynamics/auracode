$ErrorActionPreference = "Stop"

$FoundPython = $null

function Test-ValidPython($ExePath) {
    if (-not $ExePath -or -not (Test-Path $ExePath)) { return $false }
    try {
        $item = Get-Item $ExePath -ErrorAction SilentlyContinue
        if ($item.Length -eq 0) { return $false }
        $res = & $ExePath -c "import sys; print(1 if sys.version_info >= (3, 12) else 0)" 2>$null
        if ($LASTEXITCODE -eq 0 -and $res.Trim() -eq "1") {
            return $true
        }
    } catch {}
    return $false
}

$PythonsInPath = Get-Command "python.exe" -All -ErrorAction SilentlyContinue
foreach ($CandPy in $PythonsInPath) {
    if ($CandPy.Source -and (Test-ValidPython $CandPy.Source)) {
        $FoundPython = $CandPy.Source
        break
    }
}

if (-not $FoundPython) {
    foreach ($RegPath in @("HKCU:\Software\Python\PythonCore", "HKLM:\Software\Python\PythonCore")) {
        if (Test-Path $RegPath) {
            foreach ($Version in (Get-ChildItem -Path $RegPath -ErrorAction SilentlyContinue)) {
                $InstallPathKey = Join-Path $Version.PSPath "InstallPath"
                if (Test-Path $InstallPathKey) {
                    $InstallPath = (Get-ItemProperty -Path $InstallPathKey).'(default)'
                    $ExePath = Join-Path $InstallPath "python.exe"
                    if (Test-ValidPython $ExePath) {
                        $FoundPython = $ExePath
                        break
                    }
                }
            }
        }
        if ($FoundPython) { break }
    }
}

if (-not $FoundPython) {
    $SeedCandidates = @(
        (Join-Path $PSScriptRoot "..\auraseed\.bootstrapped_python\python.exe"),
        (Join-Path $env:LOCALAPPDATA "AuraSeed\base_python\python.exe")
    )
    foreach ($CheckRepoExe in $SeedCandidates) {
        if (Test-ValidPython $CheckRepoExe) {
            $FoundPython = $CheckRepoExe
            break
        }
    }
}

if (-not $FoundPython) {
    Write-Error "[AuraCode Bootstrapper] Error: Could not locate a valid base Python executable on the host."
    exit 1
}

$SrcDir = Join-Path $PSScriptRoot "src"
if ($env:PYTHONPATH) {
    $env:PYTHONPATH = "$SrcDir;$env:PYTHONPATH"
} else {
    $env:PYTHONPATH = "$SrcDir"
}

& $FoundPython -c "import sys; from auracode.cli import main; main(prog_name='auracode')" $args
exit $LASTEXITCODE

