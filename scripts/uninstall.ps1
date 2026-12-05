param(
    [switch]$KeepConfig,
    [switch]$Purge,
    [switch]$Yes
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "[scu-litget] 未检测到 uv；无法移除 uv tool 环境。" -ForegroundColor Red
    exit 1
}

$cliBin = (Get-Command scu-litget -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1)
if (-not $cliBin) {
    $fallback = Join-Path $HOME ".local\bin\scu-litget.exe"
    if (Test-Path $fallback) { $cliBin = $fallback }
}

if ($cliBin) {
    $cliArgs = @("uninstall")
    if ($KeepConfig) { $cliArgs += "--keep-config" }
    if ($Purge) { $cliArgs += "--purge" }
    if ($Yes) { $cliArgs += "--yes" }
    & $cliBin @cliArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} else {
    Write-Host "[scu-litget] 未找到 scu-litget；跳过 Skill/缓存/凭据清理，直接移除 uv tool 环境。" -ForegroundColor Yellow
}

& uv tool uninstall scu-lit *> $null
uv tool uninstall scu-litget
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "卸载完成（已清理本项目程序、私有缓存与凭据；系统 Chrome/Edge、uv、Playwright 共享缓存与用户工作区文件未删除）。" -ForegroundColor Green
