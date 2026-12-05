param(
    [switch]$Login,
    [ValidateSet("install", "skip")]
    [string]$Browser = "install",
    [switch]$SkipInit,
    [switch]$Local
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "[scu-litget] 未检测到 uv，正在安装 uv..." -ForegroundColor Cyan
    Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
    $env:Path = "$HOME\.local\bin;$env:Path"
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "[scu-litget] uv 安装失败；请手动安装 uv 后重试。" -ForegroundColor Red
    exit 1
}

# 静默移除旧版 scu-lit 隔离环境（若曾安装），避免遗留旧命令
& uv tool uninstall scu-lit *> $null

$spec = "git+https://github.com/refined-fish/scu-lit.git"
$installArgs = @("--python", "3.12", "--force")
if ($Local) {
    $repoRoot = Split-Path $PSScriptRoot -Parent
    $installArgs += @("--editable", $repoRoot)
} else {
    $installArgs += $spec
}

Write-Host "[1/4] 正在全局安装 scu-litget（含 Playwright 1.62 / CloakBrowser 0.6.5 / OCR）..." -ForegroundColor Cyan
uv tool install @installArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[2/4] 正在刷新用户 PATH 环境..." -ForegroundColor Cyan
uv tool update-shell | Out-Null

$cliBin = (Get-Command scu-litget -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1)
if (-not $cliBin) {
    $fallbackCandidates = @(
        (Join-Path $HOME ".local\bin\scu-litget.exe"),
        (Join-Path $env:USERPROFILE ".local\bin\scu-litget.exe")
    )
    $cliBin = $fallbackCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
}
if (-not $cliBin) {
    Write-Host "[scu-litget] 安装完成，但当前终端尚未找到 scu-litget。请重开终端后运行: scu-litget setup" -ForegroundColor Red
    exit 1
}

$setupArgs = @("setup", "--browser", $Browser)
if ($SkipInit) { $setupArgs += "--no-init" }
if ($Login) { $setupArgs += "--login" }

Write-Host "[3/4] 正在安装 Skill、CloakBrowser 内核并进入初始化..." -ForegroundColor Cyan
& $cliBin @setupArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[4/4] 正在运行环境自检..." -ForegroundColor Cyan
& $cliBin doctor --compact
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host ""
Write-Host "全部安装完成！账号密码保存在用户配置文件，初始化跳过后下次交互启动会再次提醒。" -ForegroundColor Green
