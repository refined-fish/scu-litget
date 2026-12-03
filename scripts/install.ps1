param(
    [switch]$Login,
    [switch]$Claude,
    [switch]$Codex
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "[scu-lit] 未检测到 uv，请先安装 uv 后重试：" -ForegroundColor Red
    Write-Host '  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"' -ForegroundColor Yellow
    exit 1
}

Write-Host "[1/4] 正在全局安装 scu-lit (litget CLI)..." -ForegroundColor Cyan
uv tool install --python 3.12 --force "git+https://github.com/refined-fish/scu-lit.git"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[2/4] 正在全局安装跨学科检索工具 paper-search..." -ForegroundColor Cyan
uv tool install --python 3.12 paper-search-mcp
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "[3/4] 正在刷新用户 PATH 环境..." -ForegroundColor Cyan
uv tool update-shell | Out-Null

$litgetBin = (Get-Command litget -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1)
if (-not $litgetBin) {
    $fallbackCandidates = @(
        (Join-Path $HOME ".local\bin\litget.exe"),
        (Join-Path $env:USERPROFILE ".local\bin\litget.exe")
    )
    $litgetBin = $fallbackCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
}

if (-not $litgetBin) {
    Write-Host "[scu-lit] 安装完成，但当前终端尚未识别到 litget，请重开终端后运行: litget setup" -ForegroundColor Yellow
    exit 0
}

$setupArgs = @("setup")
if ($Claude) { $setupArgs += "--claude" }
if ($Codex) { $setupArgs += "--codex" }
if ($Login) { $setupArgs += "--login" }

Write-Host "[4/4] 正在全局安装 literature-retrieval 技能并自检..." -ForegroundColor Cyan
& $litgetBin @setupArgs
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host ""
Write-Host "全部安装完成！请新开终端使 PATH 生效（如尚未生效）。" -ForegroundColor Green
Write-Host "提示：当 Agent 调用需要川大机构权限的命令且会话未登录或已失效时，会自动弹出浏览器登录页等待人工登录；也可随时运行 litget auth login 手动登录。" -ForegroundColor DarkGray
