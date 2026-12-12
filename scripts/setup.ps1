param(
    [string] $Python = "",
    [switch] $Recreate,
    [switch] $Dev
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvDir  = Join-Path $RepoRoot ".venv"
$VenvPy   = Join-Path $VenvDir "Scripts\python.exe"

function Resolve-BasePython([string] $Requested) {
    $candidates = @()
    if ($Requested) {
        $candidates += ,@($Requested, @())
    } else {
        $candidates += ,@("python", @())
        $candidates += ,@("py", @("-3.12"))
        $candidates += ,@("py", @("-3.11"))
        $candidates += ,@("py", @("-3"))
    }

    foreach ($cand in $candidates) {
        $exe = $cand[0]
        $prefixArgs = $cand[1]
        try {
            $verArgs = @($prefixArgs) + @("-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}'); raise SystemExit(0 if sys.version_info >= (3, 11) else 1)")
            $out = & $exe @verArgs 2>$null
            if ($LASTEXITCODE -eq 0 -and $out) {
                $pathArgs = @($prefixArgs) + @("-c", "import sys; print(sys.executable)")
                $resolved = (& $exe @pathArgs 2>$null | Select-Object -First 1).Trim()
                if ($resolved -and (Test-Path -LiteralPath $resolved)) {
                    Write-Host "[setup] Using Python $($out.Trim()) ($resolved)" -ForegroundColor Cyan
                    return $resolved
                }
            }
        } catch {
            continue
        }
    }
    throw "Python 3.11+ was not found. Install Python 3.11+ or pass -Python <path-to-python.exe>."
}

if ($Recreate -and (Test-Path -LiteralPath $VenvDir)) {
    Write-Host "[setup] Removing existing .venv ..." -ForegroundColor Yellow
    Remove-Item -LiteralPath $VenvDir -Recurse -Force
}

if (-not (Test-Path -LiteralPath $VenvPy)) {
    $basePy = Resolve-BasePython -Requested $Python
    Write-Host "[setup] Creating virtual environment at $VenvDir ..." -ForegroundColor Cyan
    & $basePy -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to create virtual environment (exit code $LASTEXITCODE)."
    }
}

# Remove any legacy standalone gemini-webapi distribution (e.g. a static site-packages
# copy left by earlier direct-URL installs) so it cannot shadow .\vendor\gemini_webapi.
$hasLegacyVendorDist = (& $VenvPy -c "import importlib.metadata as m; print('1' if any(m.distributions(name='gemini-webapi')) else '0')")
if ($LASTEXITCODE -ne 0) {
    throw "Failed to inspect installed distributions in .venv (exit code $LASTEXITCODE)."
}
if ($hasLegacyVendorDist -and $hasLegacyVendorDist.Trim() -eq "1") {
    Write-Host "[setup] Removing legacy standalone gemini-webapi distribution from .venv ..." -ForegroundColor Yellow
    & $VenvPy -m pip uninstall -y --disable-pip-version-check gemini-webapi
    if ($LASTEXITCODE -ne 0) {
        throw "Failed to uninstall legacy gemini-webapi distribution (exit code $LASTEXITCODE)."
    }
}

if ($Dev) {
    Write-Host "[setup] Installing gpool (with vendored gemini_webapi) and dev/test dependencies ..." -ForegroundColor Cyan
    & $VenvPy -m pip install --disable-pip-version-check -e "${RepoRoot}[dev]"
} else {
    Write-Host "[setup] Installing gpool runtime dependencies (with vendored gemini_webapi) ..." -ForegroundColor Cyan
    & $VenvPy -m pip install --disable-pip-version-check -e "${RepoRoot}"
}
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install gpool dependencies (exit code $LASTEXITCODE)."
}

Write-Host "[setup] Done. Next steps:" -ForegroundColor Green
Write-Host "  1. Start gateway: .\gpool.cmd   (or .\Start-GeminiPool.ps1)"
Write-Host "  2. Offline probe: .\.venv\Scripts\python.exe -B -m app --offline-probe"
if ($Dev) {
    Write-Host "  3. Run tests:     .\.venv\Scripts\pytest.exe -q"
} else {
    Write-Host "  3. Run tests:     re-run .\scripts\setup.ps1 -Dev first (installs pytest), then .\.venv\Scripts\pytest.exe -q"
}
