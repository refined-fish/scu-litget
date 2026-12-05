param(
    [switch]$Login,
    [switch]$SkipInit,
    [switch]$Local
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "[scu-lit] 未检测到 uv，请先安装 uv 后重试。" -ForegroundColor Red
    exit 1
}

$installArgs = @("--python", "3.12", "--force")
if ($Local) {
    $repoRoot = Split-Path $PSScriptRoot -Parent
    $installArgs += @("--editable", $repoRoot)
} else {
    $installArgs += "git+https://github.com/refined-fish/scu-lit.git"
}

Write-Host "[1/3] 正在更新 scu-lit（重建环境并清理旧依赖）..." -ForegroundColor Cyan
uv tool install @installArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[2/3] 正在刷新 PATH..." -ForegroundColor Cyan
uv tool update-shell | Out-Null

$litgetBin = (Get-Command litget -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1)
if (-not $litgetBin) {
    $fallback = Join-Path $HOME ".local\bin\litget.exe"
    if (Test-Path $fallback) { $litgetBin = $fallback }
}
if (-not $litgetBin) {
    Write-Host "[scu-lit] 更新完成，但当前终端尚未找到 litget，请重开终端运行 litget doctor。" -ForegroundColor Red
    exit 1
}

$setupArgs = @("setup", "--browser", "install")
if ($SkipInit) { $setupArgs += "--no-init" }
if ($Login) { $setupArgs += "--login" }

Write-Host "[3/3] 正在刷新 Skill/CloakBrowser 内核并检查初始化..." -ForegroundColor Cyan
& $litgetBin @setupArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host ""
Write-Host "更新完成；旧版本不再使用的 Python 依赖已随环境重建移除。" -ForegroundColor Green
