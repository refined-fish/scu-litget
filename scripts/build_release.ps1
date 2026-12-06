param(
    [switch]$CheckOnly
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path $PSScriptRoot -Parent
Push-Location $RepoRoot
try {
    if (Test-Path "$HOME\.cargo\bin") {
        $env:Path = "$HOME\.cargo\bin;$env:Path"
    }

    # 1. Verify .gitignore and Cargo.toml strictly exclude local governance files
    $GitIgnore = Get-Content -Raw ".gitignore"
    if ($GitIgnore -notmatch "PRINCIPLES\.local") {
        throw "Governance violation: .gitignore must exclude PRINCIPLES.local.*"
    }
    $CargoToml = Get-Content -Raw "Cargo.toml"
    if ($CargoToml -notmatch "PRINCIPLES\.local") {
        throw "Governance violation: Cargo.toml exclude list must block PRINCIPLES.local.*"
    }

    # 2. Verify git index never tracks any *.local.* file
    if (Get-Command git -ErrorAction SilentlyContinue) {
        $TrackedLocal = git ls-files | Where-Object { $_ -match "\.local\." -or $_ -match "PRINCIPLES\.local" }
        if ($TrackedLocal) {
            throw "Governance violation: local governance file is tracked by git: $TrackedLocal"
        }
    }

    if ($CheckOnly) {
        Write-Host "[package-check] Local governance exclusion checks passed." -ForegroundColor Green
        exit 0
    }

    # 3. Build release single binary and package distribution archive without any *.local.* files
    & cargo build --release
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    $DistDir = Join-Path $RepoRoot "dist"
    New-Item -ItemType Directory -Force -Path $DistDir | Out-Null
    $OutBin = Join-Path $DistDir "scu-litget-x86_64-pc-windows-msvc.exe"
    Copy-Item -Path "target\release\scu-litget.exe" -Destination $OutBin -Force

    # Verify binary never embedded PRINCIPLES.local.md header marker
    $BinBytes = [System.IO.File]::ReadAllBytes($OutBin)
    $BinAscii = [System.Text.Encoding]::UTF8.GetString($BinBytes)
    if ($BinAscii.Contains("HUMAN-AUTHORIZED-ONLY")) {
        Remove-Item -Force $OutBin -ErrorAction SilentlyContinue
        throw "Governance violation: release binary unexpectedly embedded PRINCIPLES.local.md content!"
    }

    Write-Host "[build-release] Clean single binary packaged at: $OutBin" -ForegroundColor Green
} finally {
    Pop-Location
}
