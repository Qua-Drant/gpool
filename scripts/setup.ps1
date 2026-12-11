param(
    [string] $Python = "",
    [switch] $Recreate
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvDir  = Join-Path $RepoRoot ".venv"
$VenvPy   = Join-Path $VenvDir "Scripts\python.exe"
$VendorDir = Join-Path $RepoRoot "vendor"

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

Write-Host "[setup] Installing gpool and dev/test dependencies ..." -ForegroundColor Cyan
& $VenvPy -m pip install --disable-pip-version-check -e "${RepoRoot}[dev]"
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install gpool dependencies (exit code $LASTEXITCODE)."
}

# Re-install .\vendor in editable mode last so pyproject.toml's direct URL dependency
# cannot leave a static site-packages copy that hides later git pulls under vendor/.
Write-Host "[setup] Installing vendored gemini_webapi from .\vendor (editable) ..." -ForegroundColor Cyan
& $VenvPy -m pip install --disable-pip-version-check --no-deps -e $VendorDir
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install vendored gemini_webapi (exit code $LASTEXITCODE)."
}

Write-Host "[setup] Done. Next steps:" -ForegroundColor Green
Write-Host "  1. Offline probe: .\.venv\Scripts\python.exe -B -m app --offline-probe"
Write-Host "  2. Run tests:     .\.venv\Scripts\pytest.exe -q"
Write-Host "  3. Start gateway: .\Start-GeminiPool.ps1"
