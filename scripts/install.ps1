function Install-ScuLitget {
    [CmdletBinding()]
    param(
        [switch]$SkipInit,
        [ValidateSet("install", "skip", "none")]
        [string]$Browser = "install",
        [switch]$Local,
        [string]$ScriptDir = ""
    )

    $ErrorActionPreference = "Stop"
    $RepoSlug = "refined-fish/scu-litget"

    $RootDir = if ($env:SCU_LITGET_HOME) {
        $env:SCU_LITGET_HOME
    } else {
        Join-Path $env:LOCALAPPDATA "scu-litget"
    }
    $BinDir = Join-Path $RootDir "bin"
    $TargetExe = Join-Path $BinDir "scu-litget.exe"
    New-Item -ItemType Directory -Force -Path $BinDir | Out-Null

    if ($Local) {
        $RepoRoot = if ($ScriptDir) { Split-Path $ScriptDir -Parent } else { (Get-Location).Path }
        Write-Host "[1/3] 正在从本地源码编译 scu-litget 单二进制 (release)..." -ForegroundColor Cyan
        if (Test-Path "$HOME\.cargo\bin") {
            $env:Path = "$HOME\.cargo\bin;$env:Path"
        }
        Push-Location $RepoRoot
        try {
            & cargo build --release
            if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
            $BuiltExe = Join-Path $RepoRoot "target\release\scu-litget.exe"
            if (Test-Path $TargetExe) {
                $OldExe = Join-Path $BinDir "scu-litget.old.exe"
                Remove-Item -Force $OldExe -ErrorAction SilentlyContinue
                Rename-Item -Path $TargetExe -NewName "scu-litget.old.exe" -Force -ErrorAction SilentlyContinue
            }
            Copy-Item -Path $BuiltExe -Destination $TargetExe -Force
        } finally {
            Pop-Location
        }
    } else {
        $ReleaseUrl = "https://github.com/$RepoSlug/releases/latest/download/scu-litget-x86_64-pc-windows-msvc.exe"
        Write-Host "[1/3] 正在获取 scu-litget 预编译单二进制..." -ForegroundColor Cyan
        $TmpExe = Join-Path $BinDir "scu-litget.download.exe"
        try {
            Invoke-WebRequest -Uri $ReleaseUrl -OutFile $TmpExe -UseBasicParsing
            if (Test-Path $TargetExe) {
                $OldExe = Join-Path $BinDir "scu-litget.old.exe"
                Remove-Item -Force $OldExe -ErrorAction SilentlyContinue
                Rename-Item -Path $TargetExe -NewName "scu-litget.old.exe" -Force -ErrorAction SilentlyContinue
            }
            Move-Item -Path $TmpExe -Destination $TargetExe -Force
        } catch {
            Remove-Item -Force $TmpExe -ErrorAction SilentlyContinue
            Write-Host "[scu-litget] 无法从 GitHub Releases 获取预编译二进制：$($_.Exception.Message)" -ForegroundColor Red
            exit 1
        }
    }

    $env:Path = "$BinDir;$env:Path"
    Write-Host "[2/3] 正在注册入口环境变量、同步受管 Skill 并校验前置与私有依赖..." -ForegroundColor Cyan

    $InitArgs = @("init", "--install-self", "--browser", $Browser)
    $InputRedirected = try { [Console]::IsInputRedirected } catch { $true }
    $IsInteractive = [Environment]::UserInteractive -and (-not $InputRedirected)
    if ($SkipInit -or -not $IsInteractive) {
        $InitArgs += "--skip"
    }

    & $TargetExe @InitArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

    Write-Host "[3/3] 安装完成！根目录已统一收拢至: $RootDir" -ForegroundColor Green
    Write-Host "后续升级运行: scu-litget upgrade | 彻底卸载运行: scu-litget uninstall" -ForegroundColor Green
}

if ($MyInvocation.MyCommand.Path) {
    Install-ScuLitget -ScriptDir $PSScriptRoot @args
} else {
    Install-ScuLitget
}
