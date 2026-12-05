param(
    [switch]$Purge,
    [switch]$Yes
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "[scu-lit] 未检测到 uv；无法移除 uv tool 环境。" -ForegroundColor Red
    exit 1
}

$litgetBin = (Get-Command litget -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1)
if (-not $litgetBin) {
    $fallback = Join-Path $HOME ".local\bin\litget.exe"
    if (Test-Path $fallback) { $litgetBin = $fallback }
}

if ($litgetBin) {
    $litgetArgs = @("uninstall")
    if ($Purge) { $litgetArgs += "--purge" }
    if ($Yes) { $litgetArgs += "--yes" }
    & $litgetBin @litgetArgs
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
} else {
    Write-Host "[scu-lit] 未找到 litget；跳过 Skill/缓存清理，直接移除 uv tool 环境。" -ForegroundColor Yellow
}

uv tool uninstall scu-lit
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "卸载完成。系统 Chrome/Edge、uv、Playwright 共享缓存与用户工作区文件未删除。" -ForegroundColor Green
if (-not $Purge) {
    Write-Host "配置/账号密码/会话默认保留；如需彻底清理：scripts/uninstall.ps1 -Purge" -ForegroundColor DarkGray
}
