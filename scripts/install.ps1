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

$spec = "git+https://github.com/refined-fish/scu-litget.git"
$installArgs = @("--python", "3.12", "--force")
if ($Local) {
    $repoRoot = Split-Path $PSScriptRoot -Parent
    $installArgs += @("--editable", $repoRoot)
} else {
    $installArgs += $spec
}

Write-Host "[1/3] 正在通过 uv 安装 scu-litget 主程序..." -ForegroundColor Cyan
uv tool install @installArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[2/3] 正在刷新用户 PATH 环境..." -ForegroundColor Cyan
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

Write-Host "[3/3] 正在由 scu-litget 完成初始化（受管 Skill、CloakBrowser 0.6.5 内核、配置引导与自检）..." -ForegroundColor Cyan
& $cliBin @setupArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host ""
Write-Host '安装完成！后续升级直接运行 scu-litget update，彻底卸载运行 scu-litget uninstall。' -ForegroundColor Green
